#!/usr/bin/env python3
"""Shared utilities for DJI Ronin 4D mod apply/restore scripts.

Phase 1 (RCAM over USB serial): debug bridge, SELinux disable, ADB enable.
Phase 2 (ADB over TetherKit): mount, patch, verify, restart.
"""
import atexit
import datetime
import glob
import os
import re
import platform
import pwd
import random
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from duss_reboot_wire import build_generic_request
from duss_exchange import exchange

VERBOSE = False
_noop = lambda *a, **kw: None
_log_file = None


# --- Interrupts and a closed terminal ---------------------------------------
# Used by the scripts that change /system, around the steps that must not be
# cut off: an install with its health check and rollback, or a restore.

class _SafeOut:
    """Output that cannot raise. After the terminal has gone (a closed window,
    a broken pipe) a print would otherwise raise inside a rollback or a
    restore and stop it; the text then goes to the log file only."""

    def __init__(self, inner):
        self._inner = inner

    def write(self, text):
        try:
            self._inner.write(text)
        except Exception:
            try:
                if _log_file:
                    _log_file.write(text)
            except Exception:
                pass
        return len(text)

    def flush(self):
        try:
            self._inner.flush()
        except Exception:
            pass

    def isatty(self):
        try:
            return self._inner.isatty()
        except Exception:
            return False

    def fileno(self):
        return self._inner.fileno()


def safe_output():
    """From here on printing cannot fail."""
    if not isinstance(sys.stdout, _SafeOut):
        sys.stdout = _SafeOut(sys.stdout)
    if not isinstance(sys.stderr, _SafeOut):
        sys.stderr = _SafeOut(sys.stderr)


GUARDED_SIGNALS = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)


def raise_interrupt(signum, frame):
    """Signal handler: treat a closed terminal or a kill like Ctrl-C."""
    raise KeyboardInterrupt


def set_signals(handler):
    """Set one handler for hang-up, kill and Ctrl-C: raise_interrupt, or
    signal.SIG_IGN to ignore all three.

    The handler that _start_tetherkit installs for hang-up and kill stops the
    network link and exits, which would leave a rollback or a restore without
    a connection."""
    for sig in GUARDED_SIGNALS:
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def get_signals():
    """The current handlers of the three signals, for restore_signals()."""
    return {sig: signal.getsignal(sig) for sig in GUARDED_SIGNALS}


def restore_signals(handlers):
    for sig, handler in handlers.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError, TypeError):
            pass


def protect_writes():
    """For a restore, or any run of writes with no rollback: from here to the
    end of the process an interrupt, a closed terminal or a kill is ignored,
    and printing cannot fail. Call it just before the first write."""
    safe_output()
    set_signals(signal.SIG_IGN)

# --- What the mods were made for, and third-party code pinned ---------------

# The only firmware build the mods have been verified on (X9-6K, 01.05.1802).
EXPECTED_BUILD = "eagle2_hg330_native-userdebug 9 PD1A.180720.031 17995 test-keys"

# TetherKit is third-party code that these scripts run as root. It is built
# from exactly this commit (tag v0.1.5), the one every camera test here used.
# The pin fixes the source; it is not an audit of it, and it does not cover
# Homebrew's libusb or the compiler.
TETHERKIT_REPO = "https://github.com/XiaoMiku01/TetherKit"
TETHERKIT_COMMIT = "1ded051fd243c547fd6e250a898f0164cc30561d"
TETHERKIT_VERSION = "0.1.5"

# pyserial, pinned by version and by the SHA256 of its wheel on PyPI.
PYSERIAL_REQUIREMENT = ("pyserial==3.5 --hash=sha256:"
                        "c4451db6ba391ca6ca299fb3ec7bae67a5c55dde170964c7a14ceefec02f2cf0")

TESTED_PYTHON = (3, 15)          # every camera test so far ran on this version
MIN_MACOS = (13, 3)              # TetherKit's own minimum
MIN_CMAKE = (3, 24)              # TetherKit's CMakeLists.txt
MIN_FREE_MB = 200                # for the local backups


# --- Root check (every script that connects to the camera) -------------------
# The USB network connection needs root: TetherKit and ifconfig run with sudo,
# and TetherKit starts in a new session with no terminal, so sudo cannot ask
# for a password there. Before this check, a run without sudo asked for the
# password once, did the serial step (debug bridge, SELinux permissive, adb
# over TCP) and then failed when it started TetherKit. Each script calls
# require_root() after its argument checks (so --help and a usage error work
# without sudo) and before its first dependency check, serial, adb, sudo,
# TetherKit, ifconfig or ping call. start_session(), setup_network() and
# rcam_prep() call it too, so no path can reach these steps without root.
# Exit code 1: in the exit-code table of each script, 1 is a refusal.

EXIT_NOT_ROOT = 1


def require_root():
    """Return if the script runs as root. Otherwise print the command to use
    and stop with EXIT_NOT_ROOT. Nothing is sent to the camera before."""
    if os.geteuid() == 0:
        return
    command = " ".join(["sudo $(which python3)"] + [shlex.quote(a) for a in sys.argv])
    print("ERROR: this command must start with sudo $(which python3).")
    print("  The USB network connection to the camera needs administrator rights.")
    print("  The script sent nothing to the camera.")
    print("  Run this command:")
    print(f"    {command}", flush=True)
    sys.exit(EXIT_NOT_ROOT)


def _real_home():
    """Resolve the invoking user's home, even under sudo with reset HOME."""
    user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and user:
        try:
            return pwd.getpwnam(user).pw_dir
        except KeyError:
            pass
    return os.path.expanduser("~")


# --- Local data folder (backups, pyserial) ----------------------------------
# ~/Library/Application Support/ronin4d-mod, in the real user's home also
# under sudo. RONIN4D_MOD_HOME overrides it (used by the offline tests).

def local_data_dir():
    override = os.environ.get("RONIN4D_MOD_HOME")
    if override:
        return override
    return os.path.join(_real_home(), "Library", "Application Support", "ronin4d-mod")


def _real_user_ids():
    """(uid, gid) of the user who ran sudo, or None when not running as root."""
    if os.geteuid() != 0:
        return None
    try:
        return int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"])
    except (KeyError, ValueError):
        return None


def _give_to_real_user(path):
    """Under sudo, make path belong to the real user. Never raises."""
    ids = _real_user_ids()
    if ids:
        try:
            os.chown(path, ids[0], ids[1])
        except OSError:
            pass


def ensure_local_dir(*parts):
    """Create local_data_dir()/parts (mode 700) and return it.

    Under sudo every level from the data folder down is given to the real
    user, including levels an earlier sudo run left owned by root, so a later
    run without sudo can still write there.
    """
    path = local_data_dir()
    os.makedirs(path, mode=0o700, exist_ok=True)
    _give_to_real_user(path)
    for part in parts:
        path = os.path.join(path, part)
        os.makedirs(path, mode=0o700, exist_ok=True)
        _give_to_real_user(path)
    return path


def pydeps_dir():
    return os.path.join(local_data_dir(), "pydeps")


def _add_private_packages():
    """Make the privately installed pyserial importable.

    The folder is appended, never put first, and only when `serial` cannot
    already be imported, so it cannot shadow anything.
    """
    import importlib.util
    try:
        if importlib.util.find_spec("serial") is not None:
            return
    except (ImportError, ValueError):
        pass
    path = pydeps_dir()
    if os.path.isdir(os.path.join(path, "serial")) and path not in sys.path:
        sys.path.append(path)


_add_private_packages()

TETHERKIT_BIN = os.path.join(_real_home(), ".local/bin/tetherkit-cli")
HOST_IP = "192.168.42.1"
_tetherkit_pid = None


# ---------------------------------------------------------------------------
# Logging — tee all print output to a timestamped file
# ---------------------------------------------------------------------------

class _TeeWriter:
    """Writes to both the original stream and a log file with timestamps."""

    def __init__(self, original, log_fh):
        self._original = original
        self._log_fh = log_fh
        self._at_line_start = True

    def write(self, text):
        self._original.write(text)
        if not text:
            return
        for line in text.split("\n"):
            if self._at_line_start and line:
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                self._log_fh.write(f"[{ts}] {line}\n")
            elif line:
                self._log_fh.write(f"{line}\n")
            self._at_line_start = True
        if not text.endswith("\n"):
            self._at_line_start = False
        self._log_fh.flush()

    def flush(self):
        self._original.flush()
        self._log_fh.flush()

    def fileno(self):
        return self._original.fileno()

    def isatty(self):
        return self._original.isatty()


def setup_logging(script_name):
    """Start logging to a file. Returns the log file path, or None on failure."""
    global _log_file
    try:
        log_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs")
        os.makedirs(log_dir, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        base = os.path.splitext(os.path.basename(script_name))[0]
        log_path = os.path.join(log_dir, f"{base}_{ts}.log")
        _log_file = open(log_path, "w")
        sys.stdout = _TeeWriter(sys.__stdout__, _log_file)
        sys.stderr = _TeeWriter(sys.__stderr__, _log_file)
        # Fix ownership so non-sudo runs can clean up
        user = os.environ.get("SUDO_USER")
        if os.geteuid() == 0 and user:
            try:
                pw = pwd.getpwnam(user)
                os.chown(log_dir, pw.pw_uid, pw.pw_gid)
                os.chown(log_path, pw.pw_uid, pw.pw_gid)
            except (KeyError, OSError):
                pass
        return log_path
    except OSError as e:
        print(f"  WARNING: Could not create log file ({e}). Continuing without file logging.")
        return None


def log_environment():
    """Log machine and dependency info for remote debugging."""
    print(f"  argv: {' '.join(sys.argv)}")
    print(f"  macOS: {platform.mac_ver()[0]} ({platform.machine()})")
    print(f"  Python: {sys.version.split()[0]} ({sys.executable})")
    print(f"  EUID: {os.geteuid()}, SUDO_USER: {os.environ.get('SUDO_USER', 'n/a')}")
    print(f"  HOME: {os.environ.get('HOME', 'n/a')}")
    print(f"  Resolved home: {_real_home()}")
    adb_path = shutil.which("adb")
    if adb_path:
        try:
            ver = subprocess.run(
                ["adb", "version"], capture_output=True, text=True, timeout=5,
            ).stdout.strip().split("\n")[0]
        except Exception:
            ver = "unknown"
        print(f"  adb: {adb_path} ({ver})")
    else:
        print(f"  adb: NOT FOUND")
    try:
        import serial
        print(f"  pyserial: {serial.__version__}")
    except (ImportError, AttributeError):
        print(f"  pyserial: NOT FOUND")
    tk = TETHERKIT_BIN
    print(f"  TetherKit: {tk} ({'found' if os.path.exists(tk) else 'NOT FOUND'})")
    ports = sorted(glob.glob("/dev/cu.usbmodem*"))
    print(f"  Serial ports: {', '.join(ports) if ports else 'none'}")


def log_camera_info():
    """Log the camera model and firmware once ADB is connected."""
    for prop, label in [
        ("ro.product.model", "Model"),
        ("ro.product.firmware", "Firmware"),
        ("ro.build.display.id", "Build"),
    ]:
        # No serial number is read: logs get posted, and the scripts do not
        # need one (this firmware does not set the serial property anyway).
        rc, out = adb_shell(f"getprop {prop}")
        if rc == 0 and out:
            print(f"  Camera {label}: {out}")
    rc, out = adb_shell("getenforce")
    if rc == 0:
        print(f"  SELinux: {out}")
    try:
        result = subprocess.run(
            ["adb", "devices", "-l"], capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.strip().split("\n")[1:]:
                if line.strip():
                    print(f"  ADB transport: {line.strip()}")
    except Exception:
        pass


def _run_as_user(cmd, **kwargs):
    """Run a command as the invoking user (drop root privileges, force correct HOME)."""
    user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and user:
        env = kwargs.pop("env", None) or os.environ.copy()
        env["HOME"] = _real_home()
        return subprocess.run(
            ["sudo", "-u", user, "--set-home"] + cmd, env=env, **kwargs)
    return subprocess.run(cmd, **kwargs)


def _safe_run(cmd, **kwargs):
    """subprocess.run with timeout/OSError handling. Returns result or None."""
    try:
        return subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        print(f"  ERROR: Command timed out: {cmd[0]}")
        return None
    except OSError as e:
        print(f"  ERROR: {cmd[0]}: {e}")
        return None


def _run_quiet(cmd, timeout, **kwargs):
    """subprocess.run that never raises on a hang or a missing binary.

    Returns the CompletedProcess, or None if the command timed out or could
    not be started. Output is captured unless the caller says otherwise.
    """
    if "stdout" not in kwargs and "stderr" not in kwargs:
        kwargs.setdefault("capture_output", True)
    try:
        return subprocess.run(cmd, timeout=timeout, **kwargs)
    except (subprocess.TimeoutExpired, OSError):
        return None


def _safe_run_as_user(cmd, **kwargs):
    """_run_as_user with timeout/OSError handling. Returns result or None."""
    try:
        return _run_as_user(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        print(f"  ERROR: Command timed out: {cmd[0]}")
        return None
    except OSError as e:
        print(f"  ERROR: {cmd[0]}: {e}")
        return None


def _check_missing():
    """Return list of (name, installer_tag) for missing dependencies."""
    missing = []
    if not shutil.which("adb"):
        missing.append(("adb", "adb"))
    try:
        import importlib
        import site
        importlib.invalidate_caches()
        user_site = site.getusersitepackages()
        if isinstance(user_site, str) and user_site not in sys.path:
            site.addsitedir(user_site)
        import serial
        serial.Serial
    except (ImportError, AttributeError):
        missing.append(("pyserial", "pyserial"))
    tk = TETHERKIT_BIN
    if not os.path.exists(tk):
        missing.append(("TetherKit", "tetherkit"))
    return missing


def _install_dep(tag):
    """Install a single dependency. Returns True on success."""
    if tag == "adb":
        if not shutil.which("brew"):
            print("  ERROR: Homebrew not found. Install from https://brew.sh")
            return False
        print("  Installing adb via Homebrew...")
        result = _safe_run_as_user(
            ["brew", "install", "android-platform-tools"],
            timeout=300,
        )
        return result is not None and result.returncode == 0

    if tag == "pyserial":
        return install_pyserial()

    if tag == "tetherkit":
        if not shutil.which("brew"):
            print("  ERROR: Homebrew not found. Install from https://brew.sh")
            return False
        if not shutil.which("cmake"):
            print("  Installing cmake...")
            r = _safe_run_as_user(["brew", "install", "cmake"], timeout=300)
            if r is None or r.returncode != 0:
                return False
        r = _safe_run_as_user(
            ["brew", "list", "libusb"],
            capture_output=True, timeout=10,
        )
        if r is None or r.returncode != 0:
            print("  Installing libusb...")
            r = _safe_run_as_user(["brew", "install", "libusb"], timeout=300)
            if r is None or r.returncode != 0:
                return False
        print("  Building TetherKit (this may take a minute)...")
        script = os.path.join(os.path.dirname(__file__), "setup_tetherkit.sh")
        if os.path.exists(script):
            result = _safe_run_as_user(["bash", script], timeout=600)
            return result is not None and result.returncode == 0
        if not shutil.which("git"):
            print("  ERROR: git not found.")
            return False
        clone_dir = os.path.join(tempfile.gettempdir(), "TetherKit-build")
        install_dir = os.path.join(_real_home(), ".local/bin")
        _safe_run_as_user(["rm", "-rf", clone_dir], timeout=10)
        cmds = [
            (["git", "init", "-q", clone_dir], 30),
            (["git", "-C", clone_dir, "fetch", "-q", "--depth", "1",
              TETHERKIT_REPO, TETHERKIT_COMMIT], 180),
            (["git", "-C", clone_dir, "checkout", "-q", "--detach", "FETCH_HEAD"], 30),
            (["sh", "-c", f'[ "$(git -C {clone_dir} rev-parse HEAD)" = "{TETHERKIT_COMMIT}" ]'], 30),
            (["cmake", "-B", f"{clone_dir}/build", "-S", clone_dir], 120),
            (["cmake", "--build", f"{clone_dir}/build"], 600),
        ]
        for cmd, timeout in cmds:
            result = _safe_run_as_user(cmd, timeout=timeout)
            if result is None or result.returncode != 0:
                _safe_run_as_user(["rm", "-rf", clone_dir], timeout=10)
                return False
        _safe_run_as_user(["mkdir", "-p", install_dir], timeout=10)
        result = _safe_run_as_user(
            ["cp", f"{clone_dir}/build/bin/tetherkit-cli",
             os.path.join(install_dir, "tetherkit-cli")], timeout=10)
        _safe_run_as_user(["rm", "-rf", clone_dir], timeout=10)
        if result is None or result.returncode != 0:
            return False
        _safe_run_as_user(
            ["sh", "-c", f"printf 'commit=%s\\n' '{TETHERKIT_COMMIT}' > "
                         f"'{os.path.join(install_dir, 'tetherkit-cli.build-info')}'"],
            timeout=10)
        return True

    return False


def check_dependencies():
    """Check and optionally auto-install missing dependencies. Returns True if all present."""
    missing = _check_missing()
    if not missing:
        return True

    names = [name for name, _ in missing]
    print(f"\n  Missing: {', '.join(names)}")
    try:
        answer = input(f"  Install now? [y/N] ").strip().lower()
    except EOFError:
        answer = ""
    if answer != "y":
        print("\nInstall manually:")
        for name, tag in missing:
            if tag == "adb":
                print("  brew install android-platform-tools")
            elif tag == "pyserial":
                print("  python3 scripts/prepare_camera.py --check-mac --install")
            elif tag == "tetherkit":
                print("  bash scripts/setup_tetherkit.sh")
        return False

    for name, tag in missing:
        if not _install_dep(tag):
            print(f"  ERROR: Failed to install {name}.")
            return False
        print(f"  {name}: installed")

    still_missing = _check_missing()
    if still_missing:
        names = [name for name, _ in still_missing]
        print(f"\n  Still missing after install: {', '.join(names)}")
        return False
    return True

CAMERA = 0x0100
# The retired binary mod (scripts/legacy/apply_mod.py): one instruction in this
# library. Used by restore_mod.py, which removes it, and by open_gate.py status.
LIB_PATH = "/system/lib64/camera/plugins/state/libdcam_cs_topmode_common_video.so"
LIB_BACKUP = "/data/libdcam_cs_topmode_common_video.so.bak"
LIB_FOUND = "/data/libdcam_cs_topmode_common_video.so.found"
PATCH_OFFSET = 386552
ORIGINAL_HEX = "800300b4"
PATCHED_HEX = "1c000014"
# Build 17995: the stock file (system.img of that build), and the same file
# with the 4 bytes at PATCH_OFFSET set to PATCHED_HEX.
LIB_STOCK_SHA256 = "b1d4ca596c2c3bae54bcaf10327ddb84b4d12408bfad97ff65b9da0d6cb7f7cb"
LIB_PATCHED_SHA256 = "8831976067ab44ad6bd7b978e649ba1e384e3ac22b5ce95ecf3cce22fc09974e"
# The config mod.
CONF_PATH = "/system/etc/plugins.conf"
CONF_BACKUP = "/data/plugins.conf.bak"
CONF_FOUND = "/data/plugins.conf.found"
ADB_TARGET = "192.168.42.2:5555"


# ---------------------------------------------------------------------------
# RCAM helpers (Phase 1 — USB serial, no ADB)
# ---------------------------------------------------------------------------

def _ifs(cmd):
    """Replace spaces with ${IFS} for RCAM shell injection."""
    return cmd.replace(" ", "${IFS}")


def find_serial_ports():
    """Return all CDC-ACM serial ports on macOS, sorted."""
    return sorted(glob.glob("/dev/cu.usbmodem*"))


def find_serial_port():
    """Auto-detect camera CDC-ACM serial port on macOS (single best guess)."""
    ports = find_serial_ports()
    if not ports:
        return None
    if len(ports) == 1:
        return ports[0]
    print(f"  Multiple serial ports found: {', '.join(ports)}")
    print(f"  Using {ports[0]} (override with --port)")
    return ports[0]


def open_serial(port, baudrate=8_000_000):
    import serial

    sp = serial.Serial()
    sp.port = port
    sp.baudrate = baudrate
    sp.bytesize = 8
    sp.parity = "N"
    sp.stopbits = 1
    sp.dtr = False
    sp.rts = False
    sp.timeout = 0.1
    sp.open()
    return sp


# The iq:load handler puts the path into "cd %s ; %s -b %s %s" in a 256-byte
# buffer (F206, F210), after this text. A longer command would be cut, and the
# shell would run the cut command. The debug bridge splits its payload at
# whitespace, and RCAM splits arguments at ':'.
RCAM_SYSTEM_PREFIX = "cd /system/etc/iq ; /system/bin/flatc -b /etc/iq/config.fbs "
RCAM_SYSTEM_MAX = 255


def rcam_system_length(shell_cmd):
    """Length of the string the camera gives to system() for this command."""
    return len(RCAM_SYSTEM_PREFIX) + len(f"/tmp/x;{shell_cmd};false")


def build_rcam_iq_inject(sequence, shell_cmd):
    # F223/F258: ;false forces non-zero exit so the handler responds.
    if re.search(r"[\s:]", shell_cmd) or rcam_system_length(shell_cmd) > RCAM_SYSTEM_MAX:
        raise ValueError(f"command not sendable through RCAM: {shell_cmd!r}")
    text = f"iq:load:/tmp/x;{shell_cmd};false"
    payload = (
        b"DJI-DBG-CAM rcam_dbg-cmd cmdline=rcam:"
        + text.encode("ascii")
        + b"\0"
    )
    return build_generic_request(sequence, CAMERA, 0, 0x70, payload)


def classify_response(payload):
    if len(payload) >= 3 and payload[0] == 0 and payload[1:3] == b"OK":
        return "OK", payload[3:].rstrip(b"\0")
    if payload == b"\xd6":
        return "REJECTED", b""
    return "UNKNOWN", payload


def rcam_exchange(sp, frame, timeout=5):
    reply = exchange(sp, frame, timeout, report=print if VERBOSE else _noop)
    return classify_response(reply)


def _flush(sp):
    """Drain stale data from serial buffer before sending."""
    sp.read(sp.in_waiting)


def inject(sp, seq, label, cmd, timeout=15):
    """Execute a shell command via RCAM. OK = RCAM accepted, not shell success."""
    _flush(sp)
    frame = build_rcam_iq_inject(seq, cmd)
    t0 = time.time()
    try:
        status, _ = rcam_exchange(sp, frame, timeout=timeout)
        elapsed = time.time() - t0
        print(f"  {label}: {status} ({elapsed:.2f}s)")
        return status == "OK", seq + 1
    except Exception as e:
        elapsed = time.time() - t0
        print(f"  {label}: error ({elapsed:.2f}s) - {e}")
        return False, seq + 1


def activate_debug_bridge(sp, seq):
    """Activate RCAM debug bridge. Returns (success, next_seq)."""
    last_err = None
    for name, payload in [
        ("mode=1 bit4", bytes([0x01, 0x10])),
        ("mode=1 bit4+bit2", bytes([0x01, 0x14])),
    ]:
        try:
            sp.read(sp.in_waiting)
            frame = build_generic_request(seq, CAMERA, 2, 0xC1, payload)
            reply = exchange(sp, frame, 5, report=print if VERBOSE else _noop)
            if reply and reply[0] == 0x00:
                print(f"  Debug bridge active ({name})")
                return True, seq + 1
            if reply:
                last_err = f"reply 0x{reply[0]:02x} for {name}"
            else:
                last_err = f"no reply for {name}"
        except Exception as e:
            last_err = f"{name}: {e}"
        seq += 1
    if last_err:
        print(f"  Debug bridge: {last_err}")
    return False, seq


# --- SELinux to permissive: one byte of kernel memory ------------------------
# The session start writes 0 to the enforcing byte of the kernel's
# selinux_state through /dev/mem: physical page 6649, byte 3545. The address
# comes from the kernel image of firmware 01.05.1802 (F254;
# docs/prores-422hq-cfexpress-procedure.md), so it is right only on that
# kernel. The kernel's release string (uname -r, and the banner in
# /proc/version) is "5.4.123-rt59-g1aec967f6c03-ab17995"; KERNEL_KEY is its
# source and build part. The camera checks it before it reads the page.
# uname reads no file: in the firmware's policy the RCAM shell's domain
# (start_dji_camera) cannot read /proc/version while SELinux is enforcing.
# The write stays in RAM: the camera is enforcing again after a power cycle.
KERNEL_KEY = "g1aec967f6c03-ab17995"
SELINUX_PAGE = 6649
SELINUX_BYTE = 3545
# The longest command known to have run through the injection (2026-11-19),
# after the ${IFS} substitution. The commands below stay within it.
RCAM_CMD_PROVEN = 111


def selinux_commands(tag):
    """The commands that set SELinux to permissive, as (label, command).

    Each command does its part only if the command before it left its file,
    so a command that did not run or failed stops the ones after it. The
    files carry this run's tag (lowercase letters only), so no file from an
    earlier run in the same boot is used. The first command also removes
    /tmp/pg, the file of earlier versions.

      o  the kernel's release line if it has KERNEL_KEY; else empty
      p  the page, read only if o is not empty
      f  p, renamed only if the read gave all 4096 bytes
         then the enforcing byte of f is set to 0 (toolbox dd cuts f after
         that byte), and f is written back only if it exists
    If the patch fails, f is written back as read seconds before: never
    zeros, never a page of an earlier run.
    """
    o, p, f = (f"/tmp/pg{role}{tag}" for role in "opf")
    return [
        ("Check kernel",
         f"rm -f /tmp/pg /tmp/pg?{tag};uname -r|grep {KERNEL_KEY}>{o}"),
        ("Read memory page",
         f"test -s {o}&&dd if=/dev/mem of={p} bs=4096 skip={SELINUX_PAGE} count=1"),
        ("Check full page",
         f"wc -c {p}|grep -q 4096&&mv {p} {f}"),
        ("Patch enforcing byte",
         rf"test -f {f}&&printf '\x00'|dd of={f} bs=1 seek={SELINUX_BYTE}"),
        ("Write page back",
         f"test -f {f}&&dd if={f} of=/dev/mem bs=4096 seek={SELINUX_PAGE} count=1"),
        ("Remove page files",
         f"rm -f /tmp/pg?{tag}"),
    ]


def disable_selinux(sp, seq):
    """SELinux to permissive until power-off, on the kernel of firmware
    01.05.1802 only. Fire-and-forget: the checks run on the camera, inside the
    commands (selinux_commands); the Mac waits for nothing but RCAM's usual
    reply to each command. On another kernel SELinux stays enforcing, and
    check_selinux_permissive() says why once ADB is up."""
    tag = "".join(random.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(3))
    for label, cmd in selinux_commands(tag):
        _, seq = inject(sp, seq, label, _ifs(cmd))
        time.sleep(0.3)
    return seq


def enable_adb_tcp(sp, seq):
    """Start adbd on TCP port 5555 via RCAM injection. Fire-and-forget.

    init already sets service.adb.tcp.port=5555 at each boot (F268); it is set
    again here. Earlier versions also stored persist.adb.tcp.port=5555. That
    property has no effect (F268), and it stays on /data.
    """
    _, seq = inject(sp, seq, "Set service.adb.tcp.port 5555",
                    _ifs("setprop service.adb.tcp.port 5555"))
    time.sleep(0.3)
    _, seq = inject(sp, seq, "Stop adbd",
                    _ifs("stop adbd"))
    time.sleep(1)
    _, seq = inject(sp, seq, "Start adbd",
                    _ifs("start adbd"))
    time.sleep(3)
    return seq


def rcam_prep(sp, seq):
    """Phase 1: debug bridge + SELinux + ADB enable. Returns (ok, seq).

    Fire-and-forget: no timing oracles. Each successful oracle permanently
    hangs a camera RCAM handler thread (F223), exhausting the pool and
    causing all subsequent RCAM commands to fail. Verification moves to
    ADB Phase 2 where we get real output.
    """
    require_root()
    print("\n[1] Activating debug bridge...")
    ok, seq = activate_debug_bridge(sp, seq)
    if not ok:
        print("ERROR: Debug bridge activation failed.")
        return False, seq
    time.sleep(0.5)

    print("\n[2] Disabling SELinux (fire-and-forget)...")
    seq = disable_selinux(sp, seq)
    time.sleep(0.3)

    print("\n[3] Enabling ADB over TCP (fire-and-forget)...")
    seq = enable_adb_tcp(sp, seq)
    return True, seq


def rcam_prep_auto(ports, seq):
    """Try rcam_prep on each port until one succeeds. Returns (ok, seq)."""
    if not ports:
        print("ERROR: No serial port found. Connect camera via USB and retry.")
        return False, seq
    if len(ports) > 1:
        print(f"  Serial ports found: {', '.join(ports)}")
        print(f"  Trying each port...")
    for port in ports:
        print(f"  Trying {port}...")
        try:
            sp = open_serial(port)
        except Exception as e:
            print(f"    Could not open: {e}")
            continue
        try:
            ok, seq = rcam_prep(sp, seq)
            if ok:
                return True, seq
        finally:
            sp.close()
        print(f"    No response on {port}")
    print("ERROR: Debug bridge activation failed on all serial ports.")
    return False, seq


def _ping_camera(camera_ip):
    """Single ping. Returns True if reachable."""
    try:
        result = subprocess.run(
            ["ping", "-c", "1", "-W", "1", camera_ip],
            capture_output=True, timeout=3,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def wait_for_network_after_rcam(tetherkit_bin=None):
    """Re-verify network after RCAM (adbd restart may cause USB re-enum).

    If the USB bridge drops, restarts TetherKit and reconfigures the interface.
    """
    camera_ip = ADB_TARGET.split(":")[0]
    print(f"\n  Waiting for network to stabilize ({camera_ip})...")
    time.sleep(5)
    if _ping_camera(camera_ip):
        print(f"  Camera reachable.")
        return True
    print(f"  Network dropped (USB re-enumeration). Waiting for recovery...")
    for i in range(15):
        time.sleep(2)
        if _ping_camera(camera_ip):
            print(f"  Camera reachable (recovered after ~{5 + (i+1)*2}s).")
            return True
    print(f"  Bridge did not recover. Restarting TetherKit...")
    _cleanup_tetherkit()
    time.sleep(1)
    tk_bin = tetherkit_bin or TETHERKIT_BIN
    iface = _start_tetherkit(tk_bin)
    if not iface:
        print("  ERROR: TetherKit restart failed.")
        return False
    if not _configure_interface(iface):
        print("  ERROR: Interface reconfiguration failed.")
        return False
    if _wait_for_network(camera_ip):
        print(f"  Camera reachable after TetherKit restart.")
        return True
    print(f"  WARNING: Camera still not reachable. Proceeding anyway.")
    return False


# ---------------------------------------------------------------------------
# ADB helpers (Phase 2 — over TetherKit USB network bridge)
# ---------------------------------------------------------------------------

def adb_shell(cmd, timeout=30):
    """Run a command via ADB shell. Returns (returncode, output)."""
    try:
        result = subprocess.run(
            ["adb", "-s", ADB_TARGET, "shell", cmd],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 1, f"timeout after {timeout}s"
    except OSError as e:
        return 1, f"adb could not be run: {e}"
    output = result.stdout.strip()
    if result.returncode != 0 and not output:
        output = result.stderr.strip()
    return result.returncode, output


def _get_feth_interfaces():
    """List current feth* interfaces on macOS (empty set if ifconfig fails)."""
    result = _run_quiet(["ifconfig", "-l"], 5, text=True)
    if result is None:
        return set()
    return {iface for iface in result.stdout.split() if iface.startswith("feth")}


def _cleanup_tetherkit():
    """Terminate TetherKit background process (runs as root, needs sudo kill)."""
    global _tetherkit_pid
    if _tetherkit_pid is None:
        return
    try:
        subprocess.run(
            ["sudo", "kill", str(_tetherkit_pid)],
            capture_output=True, timeout=5,
        )
        time.sleep(0.5)
        result = subprocess.run(
            ["ps", "-p", str(_tetherkit_pid)],
            capture_output=True, timeout=5,
        )
        if result.returncode == 0:
            subprocess.run(
                ["sudo", "kill", "-9", str(_tetherkit_pid)],
                capture_output=True, timeout=5,
            )
        print("  TetherKit stopped.")
    except Exception as e:
        print(f"  WARNING: TetherKit cleanup failed ({e}). "
              f"Run: sudo kill {_tetherkit_pid}")
    _tetherkit_pid = None


def _sigterm_handler(signum, frame):
    """Ensure cleanup runs on SIGTERM."""
    _cleanup_tetherkit()
    sys.exit(1)


def _remove_file(path):
    """Delete a file this run created. A failure is ignored."""
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def _start_tetherkit(tetherkit_bin):
    """Start TetherKit, discover the new feth interface. Returns interface name or None."""
    global _tetherkit_pid
    if not os.path.exists(tetherkit_bin):
        print(f"  ERROR: TetherKit not found at {tetherkit_bin}")
        print(f"  Run: bash scripts/setup_tetherkit.sh")
        return None

    _run_quiet(["sudo", "pkill", "-f", os.path.basename(tetherkit_bin)], 5)
    time.sleep(0.3)

    before = _get_feth_interfaces()

    # TetherKit's stderr goes to a private file: a new random name, mode 600,
    # never an existing file or link (this runs as root, and the temp folder
    # is shared). It is read only if the start fails, and removed before this
    # function returns; TetherKit keeps its own descriptor.
    tk_log = None
    try:
        fd, tk_log = tempfile.mkstemp(prefix="tetherkit-stderr-", suffix=".log")
        tk_err = os.fdopen(fd, "w")
        proc = subprocess.Popen(
            ["sudo", tetherkit_bin],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=tk_err,
            start_new_session=True,
        )
    except OSError as e:
        print(f"  ERROR: Could not start TetherKit: {e}")
        _remove_file(tk_log)
        return None
    _tetherkit_pid = proc.pid
    atexit.register(_cleanup_tetherkit)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _sigterm_handler)

    time.sleep(0.5)
    if proc.poll() is not None:
        _tetherkit_pid = None
        tk_err.close()
        try:
            with open(tk_log) as f:
                err_out = f.read().strip()
            if err_out:
                print(f"  TetherKit output:\n  {err_out}")
        except OSError:
            pass
        _remove_file(tk_log)
        print(f"  ERROR: TetherKit exited immediately (rc={proc.returncode})")
        return None

    # Refine to the actual TetherKit PID (child of sudo wrapper)
    try:
        result = subprocess.run(
            ["pgrep", "-P", str(proc.pid)],
            capture_output=True, text=True, timeout=5,
        )
        pids = result.stdout.strip().split()
        if pids:
            _tetherkit_pid = int(pids[0])
    except Exception:
        pass

    for _ in range(30):
        time.sleep(0.5)
        after = _get_feth_interfaces()
        new = after - before
        if new:
            iface = sorted(new)[0]
            print(f"  TetherKit: {iface} interface up")
            _remove_file(tk_log)
            return iface
    try:
        tk_err.close()
        with open(tk_log) as f:
            err_out = f.read().strip()
        if err_out:
            print(f"  TetherKit output:\n  {err_out}")
    except OSError:
        pass
    _remove_file(tk_log)
    print("  ERROR: No new feth interface appeared after 15s")
    return None


def _configure_interface(iface):
    """Configure the feth interface with the host IP."""
    result = _run_quiet(
        ["sudo", "ifconfig", iface, f"{HOST_IP}/24", "up"], 10, text=True)
    if result is None:
        print("  ifconfig: FAIL - timed out or could not be run")
        return False
    if result.returncode != 0:
        print(f"  ifconfig: FAIL - {result.stderr.strip()}")
        return False
    print(f"  ifconfig: {iface} {HOST_IP}/24 up")
    return True


def _wait_for_network(host, retries=15):
    """Wait until the camera responds to ping."""
    for _ in range(retries):
        try:
            result = subprocess.run(
                ["ping", "-c", "1", "-W", "1", host],
                capture_output=True, timeout=5,
            )
            if result.returncode == 0:
                return True
        except (subprocess.TimeoutExpired, OSError):
            pass
        time.sleep(1)
    return False


def _diagnose_adb_failure():
    """Capture diagnostic info when ADB connect fails. Output goes to log."""
    camera_ip = ADB_TARGET.split(":")[0]
    print("\n  --- ADB failure diagnostics ---")
    for label, cmd in [
        ("ARP cache", ["arp", "-n", camera_ip]),
        ("Route to camera", ["route", "-n", "get", camera_ip]),
        ("feth interfaces", ["bash", "-c", "ifconfig -l | tr ' ' '\\n' | grep feth"]),
        ("TCP probe (nc)", ["nc", "-v", "-G", "3", camera_ip, "5555"]),
    ]:
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=10,
            )
            out = (result.stdout.strip() + "\n" + result.stderr.strip()).strip()
            print(f"  {label}: {out}")
        except (subprocess.TimeoutExpired, OSError) as e:
            print(f"  {label}: {e}")
    iface = None
    try:
        result = subprocess.run(
            ["bash", "-c", "ifconfig -l | tr ' ' '\\n' | grep feth | head -1"],
            capture_output=True, text=True, timeout=5,
        )
        iface = result.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        pass
    if iface:
        print(f"  Packet capture on {iface} (3s)...")
        try:
            tcpdump = subprocess.Popen(
                ["sudo", "tcpdump", "-ni", iface, "-c", "20",
                 f"host {camera_ip} and (tcp port 5555 or icmp)"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            subprocess.run(
                ["adb", "connect", ADB_TARGET],
                capture_output=True, timeout=5,
            )
            time.sleep(3)
            tcpdump.terminate()
            out, _ = tcpdump.communicate(timeout=3)
            print(f"  tcpdump:\n{out.strip()}")
        except Exception as e:
            print(f"  tcpdump: {e}")
    print("  --- end diagnostics ---")


def _adb_server_port():
    port = os.environ.get("ANDROID_ADB_SERVER_PORT", "")
    return port if port.isdigit() else "5037"


def _adb_server_pids():
    """PIDs of adb processes listening on the ADB server port.

    Only processes whose command name is exactly 'adb' are returned, so an
    unrelated program that happens to hold the port is never killed.
    """
    result = _run_quiet(
        ["lsof", "-nP", f"-iTCP:{_adb_server_port()}", "-sTCP:LISTEN", "-t"],
        10, text=True)
    pids = []
    for token in (result.stdout.split() if result else []):
        if not token.isdigit():
            continue
        comm = _run_quiet(["ps", "-p", token, "-o", "comm="], 5, text=True)
        if comm and os.path.basename(comm.stdout.strip()) == "adb":
            pids.append(int(token))
    return pids


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kill_pid(pid, sig):
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Server owned by another user and we are not root.
        _run_quiet(["sudo", "-n", "kill", f"-{int(sig)}", str(pid)], 5)


def _restart_adb_server(quiet=False):
    """Stop the host ADB server, by force if 'adb kill-server' hangs.

    Never raises. Returns False only if adb cannot be run at all or a fresh
    server will not start; the caller's connect loop then reports the failure.
    """
    try:
        subprocess.run(["adb", "kill-server"], capture_output=True, timeout=15)
        return True
    except OSError as e:
        print(f"  ERROR: adb could not be run: {e}")
        return False
    except subprocess.TimeoutExpired:
        pass

    print("  'adb kill-server' hung. Stopping the ADB server process directly...")
    pids = _adb_server_pids()
    if not pids:
        print(f"  No adb process is listening on port {_adb_server_port()}; continuing.")
    for pid in pids:
        _kill_pid(pid, signal.SIGTERM)
    time.sleep(1)
    for pid in pids:
        if _pid_alive(pid):
            _kill_pid(pid, signal.SIGKILL)
    time.sleep(0.5)
    still = [pid for pid in pids if _pid_alive(pid)]
    if still:
        print(f"  WARNING: adb server still running (pid {still}). "
              f"Run: sudo kill -9 {' '.join(map(str, still))}")
    elif pids:
        print(f"  Stopped adb server (pid {', '.join(map(str, pids))}).")

    # Not captured: the server daemonizes, and a pipe it inherited would keep
    # this call waiting until the timeout.
    started = _run_quiet(["adb", "start-server"], 20,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if started is None or started.returncode != 0:
        print("  WARNING: 'adb start-server' did not complete. "
              "Unplug other Android devices, then retry.")
        return False
    if not quiet:
        print("  ADB server restarted.")
    return True


def connect_adb(retries=30, quiet=False, fresh_server=False):
    """Connect ADB to camera with retries and readiness poll."""
    if fresh_server:
        _restart_adb_server(quiet)
    last_msg = ""
    hung = 0
    for attempt in range(retries):
        try:
            result = subprocess.run(
                ["adb", "connect", ADB_TARGET],
                capture_output=True, text=True, timeout=10,
            )
            hung = 0
            msg = result.stdout.strip()
            if "connected" in msg.lower():
                rc, out = adb_shell("id")
                if rc == 0 and "uid=0" in out:
                    if not quiet:
                        print(f"  ADB verified: {out}")
                    return True
                if not quiet and attempt == retries - 1:
                    print(f"  ADB connected but id check failed (rc={rc}): {out}")
            if msg != last_msg and not quiet:
                print(f"  ADB: {msg}")
                last_msg = msg
        except subprocess.TimeoutExpired:
            # A hung 'adb connect' usually means a hung server. Recover once,
            # rather than burning every retry on 10-second timeouts.
            hung += 1
            if hung == 2:
                _restart_adb_server(quiet)
        except OSError as e:
            if not quiet:
                print(f"  ERROR: adb could not be run: {e}")
            return False
        if attempt < retries - 1:
            if not quiet and attempt % 10 == 9:
                print(f"  ADB not ready, retrying ({attempt + 1}/{retries})...")
            time.sleep(1)
    if not quiet:
        _diagnose_adb_failure()
    return False


def check_camera_prepared(quiet=False):
    """Quick check: ADB connected AND SELinux permissive.

    Both conditions must hold to safely skip RCAM prep. Returns True
    only when Phase 2 operations (remount, /system writes) will succeed.
    """
    if not connect_adb(retries=10, quiet=True):
        return False
    rc, out = adb_shell("getenforce")
    if rc == 0 and "permissive" in out.lower():
        if not quiet:
            print("  ADB + SELinux permissive from previous session.")
        return True
    if not quiet:
        print("  ADB reachable but SELinux is enforcing. RCAM prep required.")
    return False


def check_selinux_permissive():
    """Verify SELinux is permissive via ADB. Returns True if permissive.

    If it is not, read the firmware build and the kernel release: on another
    kernel the session start does not write kernel memory (disable_selinux),
    so SELinux stays enforcing, and the firmware is the cause to report.
    uname needs no file access, so it works while SELinux is enforcing.
    """
    rc, out = adb_shell("getenforce")
    if rc == 0 and "permissive" in out.lower():
        return True
    rc, build = adb_shell("getprop ro.build.display.id")
    build = build.strip() if rc == 0 else ""
    rc, kernel = adb_shell("uname -r")
    kernel = kernel.strip() if rc == 0 else ""
    if (build and build != EXPECTED_BUILD) or (kernel and KERNEL_KEY not in kernel):
        print(f"ERROR: this camera runs firmware build '{build or 'unreadable'}',")
        print(f"  kernel '{kernel or 'unreadable'}'.")
        print(f"  The mods are only for firmware 01.05.1802: build '{EXPECTED_BUILD}',")
        print(f"  kernel '...{KERNEL_KEY}'.")
        print("  On another kernel the scripts do not write kernel memory, so SELinux")
        print("  stays enforcing. The script changed no file on the camera.")
        return False
    print(f"  WARNING: SELinux is {out.strip() if out else 'unknown'}.")
    print("  RCAM SELinux disable may not have taken effect.")
    print("  Power-cycle the camera and retry.")
    return False


def setup_network(manual=False, tetherkit_bin=None):
    """Start TetherKit + configure network. Returns True when camera is pingable.

    With manual=True, prints instructions and waits for user confirmation.

    Root only (require_root). The sudo calls below then need no password.
    The earlier non-root path (sudo -v first) is removed: the password that
    sudo -v keeps is for this terminal only, and TetherKit starts in a new
    session with no terminal, so its sudo could not use it.
    """
    require_root()
    tk_bin = tetherkit_bin or TETHERKIT_BIN

    if manual:
        print()
        print("  " + "=" * 48)
        print("  ADB required. In separate terminals, run:")
        print(f"    1. sudo {tk_bin}")
        print(f"    2. sudo ifconfig <feth_iface> {HOST_IP}/24 up")
        print(f"    3. adb connect {ADB_TARGET}")
        print("  " + "=" * 48)
        input("\n  Press Enter when ADB is connected... ")
        rc, out = adb_shell("id")
        if rc == 0 and "uid=0" in out:
            print(f"  ADB verified: {out}")
            return True
        print(f"  ADB check failed (rc={rc}): {out}")
        return False

    print("  Starting TetherKit...")
    iface = _start_tetherkit(tk_bin)
    if not iface:
        print("  ERROR: TetherKit failed to start.")
        return False

    print("  Configuring network...")
    if not _configure_interface(iface):
        print("  ERROR: ifconfig failed.")
        return False

    camera_ip = ADB_TARGET.split(":")[0]
    print(f"  Waiting for camera network ({camera_ip})...")
    if not _wait_for_network(camera_ip):
        print(f"  WARNING: Camera not responding to ping. Proceeding anyway.")
    else:
        print("  Camera reachable.")

    return True




def adb_remount_rw():
    """Remount /system read-write via ADB shell."""
    rc, out = adb_shell("mount -o remount,rw /system")
    if rc != 0:
        print(f"  Remount: FAIL (rc={rc}) {out}")
        return False
    rc, _ = adb_shell("touch /system/.rw_test && rm /system/.rw_test")
    if rc == 0:
        print("  /system: read-write")
        return True
    print("  /system: still read-only after remount")
    return False


def _adb_cmd(args, timeout=60):
    """Run an ADB command (pull, push, etc). Returns (returncode, output)."""
    try:
        result = subprocess.run(
            ["adb", "-s", ADB_TARGET] + args,
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 1, f"timeout after {timeout}s"
    except OSError as e:
        return 1, str(e)
    output = result.stdout.strip()
    if result.returncode != 0 and not output:
        output = result.stderr.strip()
    return result.returncode, output


# Label of every file under /system that has no more specific rule in the
# camera's file_contexts ("/system(/.*)?"). Neither plugins.conf nor anything
# under /system/lib64 has a more specific rule in the 1.5.1802 firmware.
SYSTEM_FILE_CTX = "u:object_r:system_file:s0"


def _adb_file_meta(path):
    """Owner, group, mode, SELinux label and size of a camera file, or None.

    Parsed from 'ls -lZ' (toybox):
      -rw-r--r-- 1 root root u:object_r:system_file:s0 43923 2008-12-31 08:00 /path
    Returns None for anything that is not a plain file with ordinary
    permission bits, so callers fail closed.
    """
    rc, out = adb_shell(f"ls -lZ {path}", timeout=10)
    parts = out.split() if rc == 0 else []
    if len(parts) < 6 or not re.fullmatch(r"-[rwx-]{9}", parts[0]):
        return None
    if not re.fullmatch(r"u:object_r:\w+:s0", parts[4]) or not parts[5].isdigit():
        return None
    bits = "".join("0" if c == "-" else "1" for c in parts[0][1:])
    return {"owner": parts[2], "group": parts[3], "mode": f"{int(bits, 2):o}",
            "ctx": parts[4], "size": int(parts[5])}


def _local_sha256(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


# --- Private copies of camera files on this Mac ------------------------------
# The scripts run as root, and the temp folder can be shared by all users. adb
# can make the destination file of a pull again by its name. So each pull goes
# into a new folder of its own (mkdtemp: a new name, mode 700): no other user
# can put a file or a link at that name, or read the copy. Each folder is
# removed when its copy is no longer needed, and in any case when the script
# ends (normal end, sys.exit, Ctrl-C; a hang-up or a kill goes through
# sys.exit once TetherKit runs).
_private_folders = set()


def remove_private_folder(folder):
    """Remove a folder made by pull_private() and all in it. Any other path
    is left alone. Errors are ignored."""
    if folder in _private_folders:
        _private_folders.discard(folder)
        shutil.rmtree(folder, ignore_errors=True)


def _remove_private_folders():
    for folder in list(_private_folders):
        remove_private_folder(folder)


atexit.register(_remove_private_folders)


def pull_private(remote, timeout=60, run=None):
    """Pull a camera file into a new private folder.

    Returns (rc, out, local, folder): adb's result, the path of the copy
    (missing or partial if rc is not 0) and its folder. The caller removes
    the folder with remove_private_folder(). On an exception here (Ctrl-C
    too) it is removed at once, and when the script ends in any case. run is
    the adb runner (default _adb_cmd); a script with its own passes it.
    """
    folder = tempfile.mkdtemp(prefix="ronin4d_pull_")
    _private_folders.add(folder)
    local = os.path.join(folder, os.path.basename(remote) or "file")
    try:
        rc, out = (run or _adb_cmd)(["pull", remote, local], timeout=timeout)
    except BaseException:
        remove_private_folder(folder)
        raise
    return rc, out, local, folder


def adb_pull_bytes(path, label):
    """Read a camera file into memory, checked against its on-camera SHA256."""
    rc, out, local, folder = pull_private(path)
    try:
        if rc != 0:
            print(f"  {label}: pull FAIL - {out}")
            return None
        with open(local, "rb") as f:
            data = f.read()
    finally:
        remove_private_folder(folder)
    if not data or _adb_sha256(path) != _local_sha256(data):
        print(f"  {label}: pull FAIL - local copy does not match {path}")
        return None
    return data


def adb_replace_system_file(target, old_data, new_data, label,
                            expected_ctx=SYSTEM_FILE_CTX):
    """Replace a /system file by stage-and-rename. Returns True if verified.

    The new contents are pushed to <target>.new on the same filesystem, given
    the target's owner and mode and the expected label (system_file unless
    expected_ctx names another, e.g. service_contexts_file), and verified by
    SHA256 and metadata. Only then is the staged file renamed over the target
    (one atomic rename), so the target is never missing, truncated or
    half-written, and a process that has the old file open or mapped keeps
    its own copy until it restarts. Nothing on the camera changes before the
    rename except the staged file, which is removed on every exit path.

    old_data must be the target's current contents: the rename is refused if
    the target no longer matches it.
    """
    staged = target + ".new"
    old_sha, new_sha = _local_sha256(old_data), _local_sha256(new_data)

    meta = _adb_file_meta(target)
    if meta is None:
        print(f"  {label}: FAIL - cannot read owner/mode/label of {target}")
        return False
    if meta["ctx"] != expected_ctx:
        print(f"  {label}: FAIL - {target} is labelled {meta['ctx']}, "
              f"expected {expected_ctx}")
        return False
    want = dict(meta, size=len(new_data))

    def verified(path, sha):
        return _adb_sha256(path) == sha and _adb_file_meta(path) == want

    fd, local = tempfile.mkstemp(prefix="ronin4d_stage_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(new_data)
        rc, out = _adb_cmd(["push", local, staged])
        if rc != 0:
            print(f"  {label}: push FAIL - {out}")
            return False
        rc, out = adb_shell(
            f"chown {meta['owner']}:{meta['group']} {staged}"
            f" && chmod {meta['mode']} {staged}"
            f" && chcon {expected_ctx} {staged}", timeout=20)
        if rc != 0:
            print(f"  {label}: FAIL - could not set owner/mode/label on {staged}: {out}")
            return False
        if not verified(staged, new_sha):
            print(f"  {label}: FAIL - staged file did not verify "
                  f"(contents or owner/mode/label); {target} is unchanged")
            return False
        if _adb_sha256(target) != old_sha:
            print(f"  {label}: FAIL - {target} changed while staging; not replaced")
            return False
        adb_shell("sync", timeout=60)

        rc, out = adb_shell(f"mv -f {staged} {target}", timeout=30)
        if rc != 0:
            print(f"  {label}: rename FAIL - {out}")
            if _adb_sha256(target) == old_sha:
                print(f"  {target} is unchanged.")
            else:
                print(f"  State of {target} could not be confirmed. Re-run this "
                      "script before power-cycling the camera.")
            return False

        # Re-assert the label by path, then make sure nothing moved.
        adb_shell(f"restorecon {target}", timeout=20)
        ok = verified(target, new_sha)
        if not ok and _adb_sha256(target) == new_sha:
            adb_shell(
                f"chown {meta['owner']}:{meta['group']} {target}"
                f" && chmod {meta['mode']} {target}"
                f" && chcon {expected_ctx} {target}", timeout=20)
            ok = verified(target, new_sha)
        adb_shell("sync", timeout=60)
        if ok:
            print(f"  {label}: OK (staged, verified, renamed into place)")
        else:
            print(f"  {label}: FAIL - {target} did not verify after the rename. "
                  "Re-run this script before power-cycling the camera.")
        return ok
    finally:
        adb_shell(f"rm -f {staged}", timeout=10)
        if os.path.exists(local):
            os.unlink(local)


def _adb_sha256(path):
    """SHA256 of a file on the camera, or '' if it could not be read."""
    rc, out = adb_shell(f"sha256sum {path}", timeout=120)
    digest = out.split()[0].lower() if rc == 0 and out.split() else ""
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else ""


def adb_build_stamp():
    """Identifies the firmware build on the camera ('' if unreadable)."""
    rc, out = adb_shell(
        'echo "$(getprop ro.build.display.id)|$(getprop ro.build.date.utc)"')
    stamp = out.strip()
    if rc != 0 or "\n" in stamp or "'" in stamp or not stamp.replace("|", "").strip():
        return ""
    return stamp


def adb_backup_state(backup):
    """Classify a /data backup: 'missing', 'current', 'stale' or 'unknown'.

    'current' means it was stamped (in <backup>.meta) on the firmware build
    that is running now and its contents still match the recorded checksum.
    'stale' means it exists but was taken on another firmware build, taken
    before stamping existed, or changed since. A stale backup must never be
    copied over a live /system file - after a firmware change it would put
    the old firmware's file into the new firmware.
    'unknown' means the camera could not be asked (ADB error or timeout). It
    is never reported as 'missing' or 'stale': callers must not create,
    replace, move aside or restore a backup on an 'unknown' answer.
    """
    rc, out = adb_shell(f"[ -f {backup} ] && echo exists || echo absent")
    answer = out.strip()
    if rc != 0 or answer not in ("exists", "absent"):
        return "unknown"
    if answer == "absent":
        return "missing"
    rc, meta = adb_shell(f"cat {backup}.meta 2>/dev/null; echo; echo __end__")
    if rc != 0 or not meta.rstrip().endswith("__end__"):
        return "unknown"
    fields = dict(line.split("=", 1) for line in meta.splitlines() if "=" in line)
    stamp = adb_build_stamp()
    sha = _adb_sha256(backup)
    if not stamp or not sha:
        return "unknown"
    if fields.get("build") == stamp and fields.get("sha256") == sha:
        return "current"
    return "stale"


def adb_backup_file(src, backup, label="Backup", keep_current=False):
    """Copy a /system file to /data and stamp it with the firmware build.

    keep_current=False: snapshot. Always replaced with the live file.
    keep_current=True:  keep-first. An existing backup is kept only if it is
        'current' (see adb_backup_state); the caller must only use this when
        the live file has not yet been modified by its own change.
    A stale backup is moved to <backup>.stale (one generation) rather than
    deleted or reused.
    """
    state = adb_backup_state(backup)
    if state == "unknown":
        print(f"  {label}: FAIL - could not check the existing backup at {backup} "
              "(ADB error). Nothing was changed; run the script again.")
        return False
    if keep_current and state == "current":
        print(f"  {label}: keeping existing backup (same firmware build, checksum OK)")
        return True
    if state == "stale":
        adb_shell(f"mv -f {backup} {backup}.stale; rm -f {backup}.meta")
        print(f"  {label}: existing backup is from another firmware build or "
              f"unstamped; moved to {backup}.stale")
    rc, out = adb_shell(f"cp {src} {backup}", timeout=120)
    src_sha = _adb_sha256(src)
    if rc != 0 or not src_sha or _adb_sha256(backup) != src_sha:
        print(f"  {label}: FAIL - {out or 'copy does not match the source'}")
        return False
    stamp = adb_build_stamp()
    stamped = False
    if stamp:
        adb_shell(f"printf 'build=%s\\nsha256=%s\\n' '{stamp}' '{src_sha}'"
                  f" > {backup}.meta")
        stamped = adb_backup_state(backup) == "current"
    if stamped:
        print(f"  {label}: OK ({backup}, stamped for this firmware build)")
    else:
        print(f"  {label}: OK ({backup}), but it could not be stamped; restore "
              "scripts will not copy it back automatically")
    return True


def adb_backup_config():
    """Snapshot plugins.conf to /data via ADB (state before this run's change)."""
    return adb_backup_file(CONF_PATH, CONF_BACKUP, "Backup config")


# --- plugins.conf: the config mod's two known versions -----------------------
# Build 17995. The stock file is the firmware's own (system.img of that build
# and the firmware extract agree). The modded file is the same file with its
# one line "security_verify_enable=1;" set to =0. No other script changes
# plugins.conf, so these are the only two versions the config mod accepts.
# The pins are content pins: the modded file can only have come from the
# stock one, on whatever build it is found.
CONF_STOCK_SHA256 = "a9e10984aef478ad1c9fa8d43c4a2b84b830b2ef5b62479329b1cf25baee62b5"
CONF_MODDED_SHA256 = "00faaeede977390effaca50523b284a51ffdb5612fccaa790f7c1dc0f25e9ea0"
_VERIFY_KEY = b"security_verify_enable="


def plugins_conf_edit(data, old, new):
    """data with security_verify_enable=<old> set to <new>, or None.

    Exactly one line may contain the setting, and that line is the only one
    that changes. Pure function on the file's bytes.
    """
    needle = _VERIFY_KEY + str(old).encode()
    replacement = _VERIFY_KEY + str(new).encode()
    old_lines = data.split(b"\n")
    hits = [i for i, line in enumerate(old_lines) if needle in line]
    if len(hits) != 1 or old_lines[hits[0]].count(needle) != 1:
        return None
    new_lines = list(old_lines)
    new_lines[hits[0]] = old_lines[hits[0]].replace(needle, replacement)
    after = b"\n".join(new_lines)
    changed = [i for i in range(len(old_lines)) if old_lines[i] != new_lines[i]]
    if changed != hits or len(after) != len(data) - len(needle) + len(replacement):
        return None
    return after


def plugins_conf_state(data):
    """'stock', 'modded' or 'other'. By SHA256, and the edit to the other
    version must give the other pin (a check that the two pins and the edit
    agree). Anything else is never edited."""
    digest = _local_sha256(data)
    if digest == CONF_STOCK_SHA256:
        other = plugins_conf_edit(data, "1", "0")
        if other is not None and _local_sha256(other) == CONF_MODDED_SHA256:
            return "stock"
    elif digest == CONF_MODDED_SHA256:
        other = plugins_conf_edit(data, "0", "1")
        if other is not None and _local_sha256(other) == CONF_STOCK_SHA256:
            return "modded"
    return "other"


def plugins_conf_line(data):
    """The setting's value, '0' or '1', if it is on exactly one line; else ''."""
    lines = [line for line in data.split(b"\n") if _VERIFY_KEY in line]
    if len(lines) != 1 or lines[0].count(_VERIFY_KEY) != 1:
        return ""
    m = re.search(rb"security_verify_enable=([01])(?![0-9])", lines[0])
    return m.group(1).decode() if m else ""


def remote_pinned_state(path, pins):
    """State of a camera file by SHA256: the key of the matching pin in pins
    ({'stock': sha, ...}), 'other', or 'unreadable'."""
    digest = _adb_sha256(path)
    if not digest:
        return "unreadable"
    for state, sha in pins.items():
        if digest == sha:
            return state
    return "other"


def pinned_stock_copy(path, backup, stock_sha, label):
    """The stock file from a backup, as (bytes, where), or (None, ''). Reads only.

    First the backup on the camera, if its SHA256 is stock_sha (no build
    stamp is needed: the pin proves the content); it is pulled and checked
    again. Then the copy on this Mac (local_backup_load: same firmware
    build, kind 'stock', SHA256)."""
    if _adb_sha256(backup) == stock_sha:
        data = adb_pull_bytes(backup, f"{label} backup")
        if data is not None and _local_sha256(data) == stock_sha:
            return data, backup
    data = local_backup_load(path, stock_sha)
    if data is not None and _local_sha256(data) == stock_sha:
        return data, "the copy on this Mac"
    return None, ""


def camera_build_is_expected():
    """True if the camera runs EXPECTED_BUILD. Prints nothing."""
    rc, build = adb_shell("getprop ro.build.display.id")
    return rc == 0 and build.strip() == EXPECTED_BUILD


# dm-verity metadata header on the system partition (verified against the
# 1.5.1802 system image): data blocks 0..162550, hash tree blocks
# 162551..163831, then the 32 KiB metadata block at 671055872 = 163832 * 4096.
# The kernel dm-verity target only reads the data and hash-tree blocks; the
# metadata block is read once, by init, at boot. Overwriting its 4-byte magic
# with "VOFF" is therefore safe while dm-0 is active and takes effect on the
# next boot.
VOFF_OFFSET = 671055872
VOFF_HEX = "564f4646"            # "VOFF": verity disabled
VERITY_ACTIVE_HEX = "01b001b0"   # 0xb001b001 little-endian: verity enabled

# The camera has two system partitions, one per boot slot:
#   /dev/block/by-name/system    (mmcblk0p16 on the probed camera)
#   /dev/block/by-name/system_2  (mmcblk0p17 on the probed camera)
# Both carry the verity magic at VOFF_OFFSET, so the magic alone cannot tell
# them apart. The one to use is whichever is mounted at /system right now.
_SYSTEM_BY_NAME = ("/dev/block/by-name/system", "/dev/block/by-name/system_2")
_PARTITION_RE = re.compile(r"/dev/block/mmcblk\d+p\d+")
_system_dev_cache = ""


def _system_block_device():
    """Block device behind the mounted /system, e.g. '/dev/block/mmcblk0p16'.

    Read from the running system, not derived from the slot number:
      - verity active: /system is on /dev/block/dm-N, and the partition is
        the single entry in /sys/block/dm-N/slaves;
      - verity off (VOFF): /system is mounted from the partition directly,
        possibly through a by-name symlink.
    The result must also be one of the two system partitions in
    /dev/block/by-name. Returns '' (after printing why) if anything is
    unreadable or unexpected; callers must then not read or write.
    """
    global _system_dev_cache
    if _system_dev_cache:
        return _system_dev_cache

    def fail(why):
        print(f"  Cannot determine the block device behind /system: {why}")
        return ""

    rc, out = adb_shell("cat /proc/mounts")
    if rc != 0:
        return fail(f"/proc/mounts unreadable ({out})")
    sources = {f[0] for f in (line.split() for line in out.splitlines())
               if len(f) >= 2 and f[1] == "/system"}
    if len(sources) != 1:
        return fail(f"expected one /system mount, found {sorted(sources) or 'none'}")
    source = sources.pop()

    dm = re.fullmatch(r"/dev/block/(dm-\d+)", source)
    if dm:
        rc, out = adb_shell(f"ls /sys/block/{dm.group(1)}/slaves")
        slaves = out.split() if rc == 0 else []
        if len(slaves) != 1:
            return fail(f"{source} has slaves {slaves or out!r}, expected exactly one")
        dev = f"/dev/block/{slaves[0]}"
    else:
        rc, out = adb_shell(f"readlink -f {source}")
        dev = out.strip() if rc == 0 else ""
    if not _PARTITION_RE.fullmatch(dev):
        return fail(f"/system is mounted from {source}, which resolves to {dev!r}")

    rc, out = adb_shell(" ; ".join(f"readlink -f {p}" for p in _SYSTEM_BY_NAME))
    known = out.split() if rc == 0 else []
    if len(known) != len(_SYSTEM_BY_NAME) or dev not in known:
        return fail(f"{dev} is not one of the system partitions "
                    f"({', '.join(_SYSTEM_BY_NAME)} -> {known or out!r})")

    _system_dev_cache = dev
    return dev


def _read_verity_magic(dev):
    """Hex of the 4-byte verity magic on a system partition ('' on error)."""
    rc, out = adb_shell(
        f"dd if={dev} bs=1 skip={VOFF_OFFSET} count=4 2>/dev/null"
        " | xxd -p")
    return out.strip()


def adb_check_voff():
    """Check if VOFF magic is present via ADB. Returns True if found."""
    dev = _system_block_device()
    if not dev:
        print("  VOFF: unknown")
        return False
    actual = _read_verity_magic(dev)
    found = actual == VOFF_HEX
    print(f"  VOFF on {dev}: {'present' if found else f'not found ({actual})'}")
    return found


def _blockdev_ro(dev):
    """Kernel read-only flag of a block device: '0', '1' or '' if unknown."""
    rc, out = adb_shell(f"toybox blockdev --getro {dev}")
    out = out.strip()
    return out if out in ("0", "1") else ""


def adb_write_voff():
    """Write the VOFF magic via ADB. Returns True only if read back from disk.

    init marks the partition read-only (BLKROSET) after it sets up dm-verity,
    and the kernel then fails every write to it with EPERM regardless of
    SELinux mode. The flag is cleared for the write and put back afterwards.
    blockdev is a toybox applet (/system/bin/blockdev is a symlink to toybox
    on the camera); it is called as 'toybox blockdev' so it does not depend on
    the symlink.

    The 4 bytes go out as one write (bs=4) so the magic can never be left
    half-written. dd here is toolbox dd: with seek= it does not O_TRUNC, and
    its ftruncate() is rejected by the kernel on a block device and ignored.
    """
    assert VOFF_OFFSET % 4 == 0
    dev = _system_block_device()
    if not dev:
        print("  Write VOFF: REFUSED - not writing to a device that is not "
              "known to be the mounted /system.")
        return False
    before = _read_verity_magic(dev)
    if before == VOFF_HEX:
        print("  Write VOFF: already present")
        return True
    if before != VERITY_ACTIVE_HEX:
        print(f"  Write VOFF: REFUSED - expected verity magic {VERITY_ACTIVE_HEX} at "
              f"offset {VOFF_OFFSET}, found '{before}'.")
        print("  The partition layout is not the one this offset was derived for.")
        return False

    was_ro = _blockdev_ro(dev)
    print(f"  {dev} read-only flag: {was_ro or 'unknown'}")
    cleared_ro = False
    try:
        if was_ro != "0":
            rc, out = adb_shell(f"toybox blockdev --setrw {dev} 2>&1")
            cleared_ro = True
            now_ro = _blockdev_ro(dev)
            if now_ro == "1":
                print(f"  blockdev --setrw: FAIL (rc={rc}, still read-only) {out}")
                return False
            # An unreadable flag is not fatal: the dd result and the read-back
            # below decide, and a failed dd writes nothing.
            print(f"  blockdev --setrw: {'OK' if now_ro == '0' else f'flag unknown (rc={rc}) {out}'}")

        rc, out = adb_shell(
            "printf '\\x56\\x4f\\x46\\x46'"
            f" | dd of={dev} bs=4 seek={VOFF_OFFSET // 4} count=1 2>&1")
        if rc != 0:
            print(f"  Write VOFF: dd rc={rc} {out}")

        # Push the write to flash and drop the cached page, so the read-back
        # below comes from the device rather than from memory.
        adb_shell(f"sync; toybox blockdev --flushbufs {dev}", timeout=60)
        after = _read_verity_magic(dev)
        ok = after == VOFF_HEX
        if ok:
            print("  Write VOFF: OK (read back from device)")
        elif after == VERITY_ACTIVE_HEX:
            print(f"  Write VOFF: FAIL - magic unchanged ({after}). {out}")
        else:
            print(f"  Write VOFF: FAIL - magic is now '{after}', neither VOFF nor "
                  "the verity magic.")
            print("  Do NOT power-cycle the camera. Re-run this script; if it "
                  "fails again, stop and investigate.")
        return ok
    finally:
        if cleared_ro and was_ro == "1":
            adb_shell(f"sync; toybox blockdev --setro {dev}", timeout=60)
            print(f"  {dev} read-only flag restored: {_blockdev_ro(dev) or 'unknown'}")


# --- System access (dm-verity) state and preparation ------------------------

def system_access_state():
    """Whether /system can be made writable. Read-only; prints nothing.

    Returns (state, detail). state is one of:
      'ready'                VOFF on the mounted slot, /system mounted from the
                             partition itself (verity is off on this boot)
      'power-cycle-pending'  VOFF on the mounted slot, but /system is still
                             mounted through dm-verity: written on this boot
      'verity-active'        verity magic, /system mounted through dm-verity
      'unknown'              anything else, or something could not be read
    detail is a dict with 'device', 'source' and 'magic' ('' when unknown).

    This is separate from _system_block_device(), which the VOFF write uses
    and which is left exactly as it was: it does not share its cache.
    """
    detail = {"device": "", "source": "", "magic": ""}
    rc, out = adb_shell("cat /proc/mounts")
    if rc != 0:
        return "unknown", detail
    sources = {f[0] for f in (line.split() for line in out.splitlines())
               if len(f) >= 2 and f[1] == "/system"}
    if len(sources) != 1:
        return "unknown", detail
    source = sources.pop()
    detail["source"] = source

    dm = re.fullmatch(r"/dev/block/(dm-\d+)", source)
    if dm:
        rc, out = adb_shell(f"ls /sys/block/{dm.group(1)}/slaves")
        slaves = out.split() if rc == 0 else []
        if len(slaves) != 1:
            return "unknown", detail
        dev = f"/dev/block/{slaves[0]}"
    else:
        rc, out = adb_shell(f"readlink -f {source}")
        dev = out.strip() if rc == 0 else ""
    if not _PARTITION_RE.fullmatch(dev):
        return "unknown", detail
    rc, out = adb_shell(" ; ".join(f"readlink -f {p}" for p in _SYSTEM_BY_NAME))
    known = out.split() if rc == 0 else []
    if len(known) != len(_SYSTEM_BY_NAME) or dev not in known:
        return "unknown", detail
    detail["device"] = dev

    magic = _read_verity_magic(dev)
    detail["magic"] = magic
    if magic == VOFF_HEX:
        return ("power-cycle-pending" if dm else "ready"), detail
    if magic == VERITY_ACTIVE_HEX and dm:
        return "verity-active", detail
    # Includes the verity magic on a partition that is mounted directly: that
    # combination is not expected and is never written to.
    return "unknown", detail


def system_mount_mode():
    """'ro' or 'rw' for the /system mount, from /proc/mounts; '' if unknown.
    Read-only. Separate from system_access_state(), which is unchanged."""
    rc, out = adb_shell("cat /proc/mounts")
    if rc != 0:
        return ""
    modes = {f[3].split(",")[0] for f in (line.split() for line in out.splitlines())
             if len(f) >= 4 and f[1] == "/system"}
    return modes.pop() if len(modes) == 1 and modes <= {"ro", "rw"} else ""


def prepare_system_access():
    """Make sure the VOFF magic is on the mounted system partition.

    This is the first-run step of apply_config_mod.py, moved here unchanged
    so prepare_camera.py can share it. Returns:
      'ready'    VOFF was already present; nothing was written
      'written'  VOFF was written and read back; a power cycle is needed
      'failed'   the write or its verification failed (messages printed)
    """
    if adb_check_voff():
        return "ready"
    print("\n  VOFF not present. Writing dm-verity disable magic...")
    if not adb_write_voff():
        print("ERROR: VOFF write failed.")
        return "failed"
    if not adb_check_voff():
        print("ERROR: VOFF verify failed.")
        return "failed"
    print("\n" + "=" * 50)
    print("REBOOT REQUIRED")
    print("=" * 50)
    print("VOFF written. Power-cycle the camera, then run again.")
    return "written"


PREPARE_COMMAND = "sudo $(which python3) scripts/prepare_camera.py"


# --- Session start and questions (prepare_camera.py, open_gate.py) ----------

def add_session_arguments(parser):
    parser.add_argument("--port", help="Serial port (auto-detected if omitted)")
    parser.add_argument("--verbose", action="store_true",
                        help="Show DUSS protocol debug output")
    parser.add_argument("--tetherkit-bin", help="Path to tetherkit-cli binary")


def start_session(args, quiet_env=False):
    """Network, RCAM preparation if needed, ADB, SELinux permissive.

    Unlike the per-step scripts' own session start, this does not require
    VOFF: it must work on a camera that has not been prepared yet.

    Root only: require_root() stops a run without root before the first step
    (collect_diagnostics.py relies on this; it does not call it itself).
    """
    require_root()
    if not quiet_env:
        print("\n[0] Environment...")
        log_environment()
    if not check_dependencies():
        return False
    tk = getattr(args, "tetherkit_bin", None)
    port = getattr(args, "port", None)

    print("\n[1] Setting up network...")
    network_up = setup_network(tetherkit_bin=tk)
    need_rcam = True
    if network_up:
        print("\n[2] Checking for existing session...")
        if check_camera_prepared():
            need_rcam = False

    if need_rcam:
        if not network_up:
            print("  RNDIS not available yet — will retry after RCAM.\n")
        seq = random.randint(10000, 60000)
        ports = [port] if port else find_serial_ports()
        ok, seq = rcam_prep_auto(ports, seq)
        if not ok:
            return False
        if network_up:
            wait_for_network_after_rcam(tetherkit_bin=tk)
        else:
            print("\n  Waiting for RNDIS to enumerate...")
            for attempt in range(4):
                if attempt > 0:
                    print(f"  RNDIS not ready, retrying ({attempt}/3)...")
                    time.sleep(5)
                if setup_network(tetherkit_bin=tk):
                    break
            else:
                print("  ERROR: Network setup failed after RCAM.")
                return False
        print("\n[3] Connecting ADB...")
        if not connect_adb(fresh_server=True):
            print("  ERROR: Could not connect ADB.")
            return False

    if not quiet_env:
        log_camera_info()
    return check_selinux_permissive()


def ask_yes(lines, timeout=180):
    """Ask a yes/no question on the terminal. Anything but a clear yes is no,
    including no answer in time.

    No other program may be reading the terminal while this waits (a child
    script, or an `adb shell` started without its input redirected).
    """
    import select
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

# --- Firmware build and sensor head -----------------------------------------

def check_firmware_build(refuse=True):
    """Print one line about the firmware build. Returns False only when the
    build is not the verified one and refuse is True (the caller then stops
    before any write)."""
    rc, build = adb_shell("getprop ro.build.display.id")
    build = build.strip() if rc == 0 else ""
    if build == EXPECTED_BUILD:
        print("  Firmware build: OK")
        return True
    shown = build or "unreadable"
    if refuse:
        # SELinux is permissive here: the kernel is the one of build 17995
        # (disable_selinux checks it), but the Android build is another.
        print(f"ERROR: this camera runs firmware build '{shown}'.")
        print(f"  This mod was verified only on '{EXPECTED_BUILD}'.")
        print("  The script changed no file. SELinux stays permissive until the")
        print("  camera is powered off.")
        return False
    print(f"  WARNING: firmware build '{shown}' is not the verified one; continuing,")
    print("  because the restore only sets one value back.")
    return True


# The camera service points this link at the default settings file of the
# sensor head it identified. Read in libdcam_cs_cbb.so: at every service start
# it asks the HAL plugin for the camera's name (camera_imx410, camera_imx366,
# or plain "camera" when the head is not identified), and if the link points
# elsewhere it removes the link and restarts itself.
HEAD_LINK = "/data/camera/dji_default_camera_us_json_link"
_HEAD_TARGETS = {
    "/system/etc/dji_default_camera_imx410_us.json": "6k",
    "/system/etc/dji_default_camera_imx366_us.json": "8k",
    "/system/etc/dji_default_camera_us.json": "none",
}
HEAD_TEXT = {
    "6k": "X9-6K (IMX410)",
    "8k": "X9-8K (IMX366)",
    "none": "no head, or the head was not identified",
    "unknown": "not determined",
}


def mounted_head():
    """Which sensor head the camera service last identified. Read-only.

    Returns (head, target): head is '6k', '8k', 'none' or 'unknown'; target is
    the link's target as read ('' if it could not be read). One readlink; the
    whole path must match.
    """
    rc, out = adb_shell(f"readlink {HEAD_LINK}", timeout=10)
    target = out.strip() if rc == 0 else ""
    return _HEAD_TARGETS.get(target, "unknown"), target


def head_log_opinion():
    """Second opinion from the camera service's own log: '6k', '8k', 'both'
    or '' (no sensor named, or the log could not be read). A dump with a time
    limit, filtered on the camera; never a stream."""
    rc, out = adb_shell(
        "LD_PRELOAD=libdcam_hook.so logcat -d -t 3000 2>/dev/null"
        " | grep -o -E 'imx(410|366)_sensor' | sort -u", timeout=20)
    if rc != 0:
        return ""
    seen = set(out.split())
    if seen == {"imx410_sensor"}:
        return "6k"
    if seen == {"imx366_sensor"}:
        return "8k"
    return "both" if len(seen) == 2 else ""


def check_head_for_apply():
    """For the open-gate apply scripts, before any write. Prints one line.

    Returns False only for a positive 8K reading: the open-gate files are for
    the 6K head. An unidentified or undetermined head is a warning, because
    this check has been seen on few cameras and must not block a verified
    path.
    """
    head, target = mounted_head()
    if head == "6k":
        print(f"  Sensor head: {HEAD_TEXT[head]}")
        return True
    if head == "8k":
        print(f"ERROR: the camera has the {HEAD_TEXT[head]} head mounted.")
        print("  Open gate here is for the X9-6K head only. Nothing was changed.")
        return False
    print(f"  WARNING: sensor head {HEAD_TEXT[head]} "
          f"({HEAD_LINK} -> {target or 'unreadable'}).")
    print("  Open gate is for the X9-6K head only. Continuing.")
    return True


# --- Display desqueeze ---------------------------------------------------------
# With display desqueeze on (1.33x), one camera's camera service restarted at
# the autofocus step's Open Gate check (2026-12-04); with it off, the same
# install completed. The cause is not known, so the open-gate install scripts
# do not start while it is on.
#
# Where the value is kept (the camera service's log and libdcam_usm_v2.so):
#   - The service keeps the X9-6K head's user settings in this file ("usm_init
#     ... cur_usf_name:/data/camera/dji_current_camera_imx410_us.json") and,
#     at every start, applies display_desqueeze from it ("apply
#     node:display_desqueeze", then "set display desqueeze: [1.000000]").
#   - The touchscreen program gets the factor from the service at its start
#     ("get display desqueeze ratio", then "init push desqueeze Ratio"). It
#     keeps no copy of its own.
#   - The value is a 4-byte little-endian float as 8 hex digits, as in the
#     default file /system/etc/dji_default_camera_imx410_us.json ("0000803f",
#     1.0). With the setting off, the log shows 1.000000; at 1.5x, 1.500000.
#   - A changed setting is saved after a delay of 10 s (0x989680 us, passed to
#     usf_user_setting_set_auto_save). So the file can lag a change by about
#     10 s; the messages say to wait 15 s.
#   - The file has two display_desqueeze entries (comm_still, and comm_video
#     with a soft link to it), as in the default file.
DESQUEEZE_FILE = "/data/camera/dji_current_camera_imx410_us.json"
DESQUEEZE_WAIT_S = 15
# Given by open_gate.py to its install steps after the user confirmed, at its
# start, that display desqueeze is off when the file could not be read.
# It never overrides a value read as on.
DESQUEEZE_CONFIRMED_OPTION = "--desqueeze-off-confirmed"
DESQUEEZE_ON_LINES = [
    "The open-gate install scripts do not start while display desqueeze is on.",
    "On one camera with display desqueeze on, the camera service restarted",
    "during the autofocus check of the install. The cause is not known yet.",
    "Turn off display desqueeze on the camera. Wait "
    f"{DESQUEEZE_WAIT_S} seconds: the camera",
    "saves the setting approximately 10 seconds after a change. Then run the",
    "command again. Keep display desqueeze off until the install ends.",
]
DESQUEEZE_QUESTION = [
    "The script could not read the display desqueeze setting.",
    "Look at the camera's touchscreen. Is display desqueeze off?",
    f"(If it is on: type n, turn it off, wait {DESQUEEZE_WAIT_S} seconds and run the",
    "command again.)",
]


def parse_display_desqueeze(data):
    """Read display desqueeze from the bytes of DESQUEEZE_FILE. Pure.

    Returns (state, ratio, detail): state is 'off' (factor 1.0), 'on' (a
    factor above 1.0) or 'unknown'. ratio is the factor (None if unknown);
    detail is the factor as text, or why the state is unknown. Every
    display_desqueeze entry must be a factor and all must agree; anything
    else is 'unknown', never a guess.
    """
    import json
    import math
    import struct
    if not data:
        return "unknown", None, "the settings file is empty"
    try:
        tree = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "unknown", None, "the settings file is not complete JSON"
    found = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "display_desqueeze":
                    found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(tree)
    if not found:
        return "unknown", None, "the settings file has no display_desqueeze entry"
    ratios = []
    for value in found:
        digits = value.split(";", 1)[0] if isinstance(value, str) else ""
        if not re.fullmatch(r"[0-9a-fA-F]{8}", digits):
            return "unknown", None, f"a display_desqueeze entry is not a factor ({value!r:.40})"
        ratio = struct.unpack("<f", bytes.fromhex(digits))[0]
        # 1.0 is off; every other factor is above 1.0 (1.33x to 2x seen).
        if not (math.isfinite(ratio) and 0.999 <= ratio <= 4.0):
            return "unknown", None, f"a display_desqueeze entry is not a factor ({digits})"
        ratios.append(ratio)
    if max(ratios) - min(ratios) > 0.001:
        return "unknown", None, ("the display_desqueeze entries disagree ("
                                 + ", ".join(_factor_text(r) for r in ratios) + ")")
    ratio = ratios[0]
    if abs(ratio - 1.0) <= 0.001:
        return "off", ratio, _factor_text(ratio)
    return "on", ratio, _factor_text(ratio)


def _factor_text(ratio):
    """1.33x, 1.5x, 2x: as the camera shows the factors."""
    return f"{ratio:.2f}".rstrip("0").rstrip(".") + "x"


def read_display_desqueeze():
    """Read the saved display desqueeze setting. Read-only: one pull of
    DESQUEEZE_FILE. Returns (state, ratio, detail) as parse_display_desqueeze."""
    data = adb_pull_bytes(DESQUEEZE_FILE, "Read camera settings")
    if data is None:
        return "unknown", None, f"{DESQUEEZE_FILE} could not be read"
    return parse_display_desqueeze(data)


def add_desqueeze_argument(parser):
    """The open-gate install scripts accept DESQUEEZE_CONFIRMED_OPTION (from
    open_gate.py only; not in --help)."""
    import argparse
    parser.add_argument(DESQUEEZE_CONFIRMED_OPTION, dest="desqueeze_off_confirmed",
                        action="store_true", help=argparse.SUPPRESS)


def print_desqueeze_refusal(detail):
    print(f"ERROR: display desqueeze is on ({detail}). Nothing was changed.")
    for line in DESQUEEZE_ON_LINES:
        print(f"  {line}")


def check_desqueeze_for_apply(confirmed=False):
    """For the open-gate install scripts, before any change and after the
    head check. Prints one line, or the refusal. Returns True to continue.

    On: refuse. Not readable: ask the user, unless open_gate.py already asked
    in this install (confirmed). The user can see the setting on the
    touchscreen; a script that only stopped could block the install on a
    camera whose file it cannot read, with nothing the user can do.
    """
    state, _, detail = read_display_desqueeze()
    if state == "off":
        print(f"  Display desqueeze: off ({detail})")
        return True
    if state == "on":
        print_desqueeze_refusal(detail)
        return False
    print(f"  Display desqueeze: not read - {detail}.")
    if confirmed:
        print("  At the start of open_gate.py you confirmed that it is off. Continuing.")
        return True
    if ask_yes(DESQUEEZE_QUESTION):
        return True
    print("ERROR: display desqueeze was not confirmed off. Nothing was changed.")
    print(f"  Turn off display desqueeze, wait {DESQUEEZE_WAIT_S} seconds, then run the "
          "command again.")
    return False


# --- Copies of the camera's files on this Mac -------------------------------
# <data folder>/backups/build-<build id>/manifest.json
#                                       /stock/<file name>
#                                       /as-found/<file name>.<12 hex of SHA256>
#
# Keyed by firmware build only; no camera identity is read. kind 'stock' =
# verified against the script's pinned stock SHA256: only those can ever be
# written back to a camera, and a stock file is the same on every camera
# running that build. kind 'as-found' = a snapshot of a file that has no pin,
# for a person to look at. It is named by its content, so copies taken from
# different cameras, or from one camera in different states, never replace
# one another.

BACKUP_LAYOUT = 2
_backup_dir_cache = None


def _local_backup_folder():
    """(folder, build stamp) for the build the camera runs. Raises OSError."""
    global _backup_dir_cache
    if _backup_dir_cache:
        return _backup_dir_cache
    stamp = adb_build_stamp()
    if not stamp:
        raise OSError("could not read the camera's firmware build")
    import hashlib
    folder = ensure_local_dir(
        "backups", "build-" + hashlib.sha256(stamp.encode()).hexdigest()[:12])
    _backup_dir_cache = (folder, stamp)
    return _backup_dir_cache


def _read_manifest(folder):
    """The manifest's file entries ({} if absent, unreadable or another layout)."""
    import json
    try:
        with open(os.path.join(folder, "manifest.json")) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("layout") != BACKUP_LAYOUT:
        return {}
    files = data.get("files")
    return files if isinstance(files, dict) else {}


def _write_manifest(folder, files):
    """Atomically: a temporary file, then a rename."""
    import json
    path = os.path.join(folder, "manifest.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"layout": BACKUP_LAYOUT, "files": files}, f, indent=1,
                  sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    _give_to_real_user(tmp)
    os.replace(tmp, path)


def local_backup_save(remote_path, data, pinned_sha256=None):
    """Keep a copy of a camera file on this Mac. Keep-first. Never raises.

    data must be the file as it is on the camera before this run changes it.
    With pinned_sha256 the copy is saved (as 'stock') only if data matches it;
    without, it is saved as 'as-found', one file per distinct content.
    Prints one line. Returns True if a good copy is on disk afterwards. A
    failure is a warning: the camera-side backup and the exact reversal of
    every patch do not depend on this.
    """
    name = os.path.basename(remote_path)
    try:
        import hashlib
        digest = hashlib.sha256(data).hexdigest()
        if pinned_sha256 and digest != pinned_sha256:
            print(f"  Local copy on this Mac: not saved ({name} is not the stock file)")
            return False
        folder, stamp = _local_backup_folder()
        kind = "stock" if pinned_sha256 else "as-found"
        rel = f"stock/{name}" if pinned_sha256 else f"as-found/{name}.{digest[:12]}"
        ensure_local_dir("backups", os.path.basename(folder), kind)
        path = os.path.join(folder, *rel.split("/"))
        manifest = _read_manifest(folder)
        entry = manifest.get(rel)
        if os.path.exists(path):
            with open(path, "rb") as f:
                have = hashlib.sha256(f.read()).hexdigest()
            if entry and entry.get("sha256") == have == digest:
                print(f"  Local copy on this Mac: kept ({name})")
                return True
            # Does not match its manifest entry or these bytes: set it aside,
            # never overwrite it silently.
            os.replace(path, path + ".aside")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        _give_to_real_user(tmp)
        os.replace(tmp, path)
        manifest[rel] = {
            "remote_path": remote_path, "sha256": digest, "size": len(data),
            "build": stamp, "kind": kind,
            "saved": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        _write_manifest(folder, manifest)
        print(f"  Local copy on this Mac: saved ({name})")
        return True
    except Exception as e:                    # a full disk, permissions, anything
        print(f"  WARNING: no local copy of {name} on this Mac ({e}). Continuing;")
        print("  the camera-side backup and the restore do not depend on it.")
        return False


def local_backup_load(remote_path, pinned_sha256):
    """The stock file from this Mac's copy, or None. Never raises.

    Returned only if the copy was saved for the firmware build the camera
    runs now, is of kind 'stock', and its bytes match both its manifest entry
    and the caller's pinned stock SHA256.
    """
    try:
        import hashlib
        folder, stamp = _local_backup_folder()
        name = os.path.basename(remote_path)
        entry = _read_manifest(folder).get(f"stock/{name}") or {}
        if (entry.get("kind") != "stock" or entry.get("build") != stamp
                or entry.get("remote_path") != remote_path
                or entry.get("sha256") != pinned_sha256):
            return None
        with open(os.path.join(folder, "stock", name), "rb") as f:
            data = f.read()
        return data if hashlib.sha256(data).hexdigest() == pinned_sha256 else None
    except Exception:
        return None


# --- Mac preflight ----------------------------------------------------------

def install_pyserial():
    """Install the pinned pyserial into the private folder, as the real user.

    `pip install --target` does not touch the Python installation, so pip's
    override flag for system packages is not needed. pyserial is pure Python, so the folder works for
    any Python version. Returns True if `serial` can be imported afterwards.
    """
    print("  Installing pyserial (pinned, into this tool's own folder)...")
    try:
        target = ensure_local_dir("pydeps")
        req = os.path.join(local_data_dir(), "pyserial-requirement.txt")
        with open(req, "w") as f:
            f.write(PYSERIAL_REQUIREMENT + "\n")
        _give_to_real_user(req)
    except OSError as e:
        print(f"  ERROR: {e}")
        return False
    result = _safe_run_as_user(
        [sys.executable, "-m", "pip", "install", "--quiet", "--no-deps",
         "--require-hashes", "--target", target, "-r", req], timeout=180)
    if result is None or result.returncode != 0:
        return False
    if target not in sys.path:
        sys.path.append(target)
    import importlib
    importlib.invalidate_caches()
    try:
        import serial
        serial.Serial
        return True
    except (ImportError, AttributeError):
        return False


def tetherkit_stamp():
    """'pinned', 'other commit', 'no stamp' or 'missing' for the installed binary."""
    binary = TETHERKIT_BIN if os.path.exists(TETHERKIT_BIN) else ""
    if not binary:
        return "missing"
    try:
        with open(binary + ".build-info") as f:
            fields = dict(line.strip().split("=", 1) for line in f if "=" in line)
    except OSError:
        return "no stamp"
    return "pinned" if fields.get("commit") == TETHERKIT_COMMIT else "other commit"


def _version_tuple(text):
    m = re.search(r"(\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _tool_output(cmd, timeout=20):
    r = _run_quiet(cmd, timeout, text=True)
    return (r.stdout or "").strip() if r is not None and r.returncode == 0 else None


def preflight_checks():
    """Look at this Mac. Read-only. Returns a list of (name, state, detail, fix):
    state is 'ok', 'note' or 'MISSING'; fix is the command to run, or ''."""
    out = []

    def add(name, state, detail, fix=""):
        out.append((name, state, detail, fix))

    mac = _version_tuple(platform.mac_ver()[0])
    add("macOS", "ok" if mac and mac >= MIN_MACOS else "MISSING",
        f"{platform.mac_ver()[0] or 'unknown'} on {platform.machine()}",
        "" if mac and mac >= MIN_MACOS else
        f"TetherKit needs macOS {MIN_MACOS[0]}.{MIN_MACOS[1]} or later")
    py = sys.version_info[:2]
    if py >= TESTED_PYTHON:
        add("Python", "ok", f"{py[0]}.{py[1]} ({sys.executable})")
    elif py >= (3, 9):
        add("Python", "note", f"{py[0]}.{py[1]} ({sys.executable}); the scripts were "
            f"tested on {TESTED_PYTHON[0]}.{TESTED_PYTHON[1]} only")
    else:
        add("Python", "MISSING", f"{py[0]}.{py[1]}", "brew install python")
    if os.geteuid() == 0 and not os.environ.get("SUDO_USER"):
        add("Launch", "note", "running as root without sudo; use: "
            "sudo $(which python3) scripts/<script>.py")
    else:
        add("Launch", "ok", "sudo" if os.geteuid() == 0 else
            "not root (camera scripts need: sudo $(which python3) scripts/<script>.py)")

    clt = _tool_output(["xcode-select", "-p"])
    add("Xcode Command Line Tools", "ok" if clt else "MISSING", clt or "not found",
        "" if clt else "xcode-select --install")
    add("git", "ok" if shutil.which("git") else "MISSING", shutil.which("git") or "not found",
        "" if shutil.which("git") else "xcode-select --install")
    brew = shutil.which("brew")
    add("Homebrew", "ok" if brew else "MISSING", brew or "not found",
        "" if brew else "see https://brew.sh")
    add("adb", "ok" if shutil.which("adb") else "MISSING", shutil.which("adb") or "not found",
        "" if shutil.which("adb") else "brew install android-platform-tools")

    tk = tetherkit_stamp()
    need_build = tk == "missing"
    if tk == "missing":
        add("TetherKit", "MISSING", "not installed", "bash scripts/setup_tetherkit.sh")
    else:
        binary = TETHERKIT_BIN
        version = (_tool_output([binary, "--version"]) or "version unknown").splitlines()[0]
        text = {"pinned": f"built from the pinned commit {TETHERKIT_COMMIT[:12]}",
                "no stamp": "no build stamp (built before the pin); acceptable",
                "other commit": "built from ANOTHER commit than the pinned one"}[tk]
        add("TetherKit", "ok" if tk != "other commit" else "note", f"{version}; {text}",
            "" if tk != "other commit" else "bash scripts/setup_tetherkit.sh")
    # Only needed to build TetherKit.
    kind = "MISSING" if need_build else "note"
    cmake = _version_tuple(_tool_output(["cmake", "--version"]) or "")
    if cmake and cmake >= MIN_CMAKE:
        add("cmake", "ok", f"{cmake[0]}.{cmake[1]}")
    else:
        add("cmake (to build TetherKit)", kind,
            f"{'%d.%d' % cmake if cmake else 'not found'}; need {MIN_CMAKE[0]}.{MIN_CMAKE[1]} or later",
            "brew install cmake")
    cxx = _run_quiet(["c++", "-std=c++23", "-x", "c++", "-fsyntax-only", "-"], 30,
                     input="int main(){}\n", text=True)
    if cxx is not None and cxx.returncode == 0:
        add("C++23 compiler", "ok", "c++ accepts -std=c++23")
    else:
        add("C++23 compiler (to build TetherKit)", kind, "c++ does not accept -std=c++23",
            "update the Xcode Command Line Tools (softwareupdate, or xcode-select --install)")
    usb = _run_quiet(["brew", "list", "libusb"], 20) if brew else None
    if usb is not None and usb.returncode == 0:
        add("libusb", "ok", "installed with Homebrew")
    else:
        add("libusb (to build TetherKit)", kind, "not found", "brew install libusb")

    try:
        import importlib
        importlib.invalidate_caches()
        import serial
        where = os.path.dirname(os.path.dirname(serial.__file__))
        add("pyserial", "ok", f"{getattr(serial, '__version__', '?')} "
            f"({'this tool''s own folder' if where == pydeps_dir() else where})")
    except Exception:
        add("pyserial", "MISSING", "not importable",
            "python3 scripts/prepare_camera.py --check-mac --install")

    try:
        base = local_data_dir()
        probe = base if os.path.isdir(base) else _real_home()
        free = shutil.disk_usage(probe).free // (1024 * 1024)
        add("Free disk space", "ok" if free >= MIN_FREE_MB else "MISSING",
            f"{free} MB free for the local backups (need {MIN_FREE_MB})")
    except OSError as e:
        add("Free disk space", "note", f"could not be read ({e})")
    ports = glob.glob("/dev/cu.usbmodem*")
    add("Camera serial port", "ok" if ports else "note",
        ", ".join(ports) if ports else
        "none: the camera is not connected, is off, or another app holds the port")
    return out


def preflight(install=False):
    """Print the table. With install=True, offer to install what is missing.
    Returns 0 if nothing required is missing afterwards, else 1."""
    def show(checks):
        print()
        for name, state, detail, fix in checks:
            print(f"  [{state:^7}] {name}: {detail}")
            if fix:
                print(f"            -> {fix}")
        return [c for c in checks if c[1] == "MISSING"]

    missing = show(preflight_checks())
    if not missing:
        print("\nThis Mac has everything the scripts need.")
        return 0
    if not install:
        print(f"\n{len(missing)} item(s) missing. Nothing was installed. Run the commands")
        print("shown, or: python3 scripts/prepare_camera.py --check-mac --install")
        return 1
    print("\nInstalling what can be installed (adb, pyserial, TetherKit)...")
    if not check_dependencies():
        return 1
    return 1 if show(preflight_checks()) else 0


# --- Camera service restart and health check --------------------------------
# Moved here unchanged from apply_open_gate_playback.py (which keeps its old
# names as aliases), so the config mod and restore_mod.py share it. With
# init_checks=False (the default) it prints exactly what it printed there.

def camera_service_pid():
    rc, out = adb_shell("pidof dji_camera3", timeout=10)
    first = out.split()[0] if rc == 0 and out.strip() else ""
    return first if first.isdigit() else ""


def tombstone_listing():
    _, out = adb_shell("ls -l /data/tombstones/ 2>/dev/null", timeout=10)
    return out


def _wait_until(predicate, seconds):
    for _ in range(seconds):
        if predicate():
            return True
        time.sleep(1)
    return predicate()


# The service is "sh start_dji_camera.sh" with dji_camera3 as its child, so init
# reports a crash of dji_camera3 as the shell's exit status (128 + signal).
# Lifecycle lines of a normal stop/start ("starting service", "Sending signal 9",
# "received signal 9") do not match. 143 (SIGTERM) is excluded: it can only
# come from the check's own fallback kill. The GUI script's pattern, with that
# one exclusion.
_CAMERA_INIT_FAILURE = re.compile(
    r"incorrect label|no domain transition|could not (start|restart|ctl)"
    r"|cannot find|cannot execve|exited with status (?!143\b)[1-9]"
    r"|(killed by|received) signal (4|5|6|7|8|11|31)\b", re.IGNORECASE)


# A line that init itself wrote: after the timestamp (and the "(comm)" tag
# this camera's kernel puts on each line), the text starts with init's log
# tag "init: ". The word "init" elsewhere is not enough: the camera service's
# own lines contain it ("...initialize finished", "log msg init finished").
# The "(init)" tag alone is not enough either: the kernel's send_signal debug
# lines carry it, and so did a "StorageDeviceCamPerf" line from a camera
# library. A tag other than "(init)" is refused.
_INIT_OWN_LINE = re.compile(r"(?:\[[^\]]*\]\s*)?(?:\(init\)\s*)?init: ")


def _init_own_lines(text):
    """The lines of dmesg output that init wrote (see _INIT_OWN_LINE)."""
    lines = (line.strip() for line in text.splitlines())
    return {line for line in lines if _INIT_OWN_LINE.match(line)}


def _camera_init_lines():
    """init's kernel-log lines about the camera service (and label errors)."""
    _, out = adb_shell("dmesg | grep -iE 'dji_camera3|incorrect label'", timeout=20)
    return _init_own_lines(out)


def restart_camera_service_and_check(stable_seconds=30, init_checks=False):
    """Restart the camera service through init and check that it stays up.

    Returns True only if a new process is running, it keeps the same PID for
    stable_seconds, and no new tombstone appears. The service reads the IQ
    file and loads its plugins when it starts, so a start on bad files shows
    here as a missing process, a changing PID or a tombstone.

    init_checks=True also requires init.svc.dji_camera3 = running and no new
    init failure line in the kernel log, and prints how many new init lines
    about the service it saw (with --verbose, the lines themselves), with a
    warning if it saw none.
    """
    old_pid = camera_service_pid()
    tombstones_before = tombstone_listing()
    init_before = _camera_init_lines() if init_checks else set()
    print(f"  Stopping the camera service (PID {old_pid or 'none'})...")
    try:
        adb_shell("setprop dji.camera_service 0", timeout=10)
        gone = _wait_until(lambda: not camera_service_pid(), 10)
        if not gone:
            adb_shell("kill $(pidof dji_camera3)", timeout=10)
            gone = _wait_until(lambda: camera_service_pid() != old_pid, 10)
    finally:
        # Always ask init to start it again, even on Ctrl-C.
        print("  Starting the camera service...")
        adb_shell("setprop dji.camera_service 1", timeout=10)

    ok = True

    def check(label, passed, detail=""):
        nonlocal ok
        ok = ok and passed
        print(f"  {label}: {'OK' if passed else 'FAIL'}{' - ' + detail if detail else ''}")

    check("Old process stopped", gone)
    _wait_until(camera_service_pid, 20)
    pid = camera_service_pid()
    check("Camera service running", bool(pid) and pid != old_pid,
          f"PID {old_pid or 'none'} -> {pid or 'none'}")
    if init_checks:
        _, state = adb_shell("getprop init.svc.dji_camera3", timeout=10)
        state = state.strip()
        check("init.svc.dji_camera3 = running", state == "running", state or "(empty)")
    if pid:
        print(f"  Watching the process for {stable_seconds} seconds...")
        stable = True
        for _ in range(stable_seconds // 5):
            time.sleep(5)
            if camera_service_pid() != pid:
                stable = False
                break
        check("PID stable (not restarting)", stable)
    if init_checks:
        new_lines = _camera_init_lines() - init_before
        errors = sorted(line for line in new_lines if _CAMERA_INIT_FAILURE.search(line))
        about = sum(1 for line in new_lines if "dji_camera3" in line)
        check("No init errors in dmesg", not errors,
              "; ".join(errors) if errors else
              f"{about} new init line{'' if about == 1 else 's'} about dji_camera3")
        if not errors and not about:
            # init logs every start of the service, so the kernel log was not
            # read or did not show it. Not a failure: the other checks apply.
            print("  WARNING: no new init line about the restart, so the dmesg "
                  "check saw nothing.")
        if VERBOSE:
            for line in sorted(new_lines):
                print(f"    {line}")
    check("No new tombstones", tombstone_listing() == tombstones_before)
    return ok


def finalize_system():
    """Flush and return /system to read-only. Not fatal if the remount fails."""
    adb_shell("sync", timeout=60)
    rc, out = adb_shell("mount -o remount,ro /system", timeout=20)
    if rc == 0:
        print("  /system: synced, read-only")
    else:
        print(f"  /system: synced; remount read-only failed ({out})")


def finalize_system_quietly():
    """finalize_system() for a `finally:` block: an error in it is printed and
    never replaces the script's exit code or its own error."""
    try:
        finalize_system()
    except Exception as e:
        try:
            print(f"  /system: the remount to read-only could not be run ({e!r})")
        except Exception:
            pass


def service_note(pid_before):
    """Line for a failure text: was the service running before the change?"""
    if pid_before:
        return None
    return ("  The camera service was not running before the change either; "
            "the file is probably not the cause.")
