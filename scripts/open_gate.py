#!/usr/bin/env python3
"""Open gate (6K 3:2) on the X9-6K: status, install and restore in one place.

EXPERIMENTAL, like the steps it runs. Firmware 01.05.1802 only.

This script changes nothing on the camera by itself. It reads the camera's
state and runs the existing per-step scripts, one after another, each as its
own program with its own checks, questions, log file and rollback:

  install   1. prepare_camera.py              (once; then a power cycle)
            2. cst_open_gate.py               (sensor modes; then a power cycle)
            3. apply_gui_open_gate.py         (patch set g6-open-gate-ui)
            4. apply_open_gate_playback.py    (skip with --without-playback)
            5. apply_open_gate_af.py          (skip with --without-af)
  restore   restore_open_gate_af.py, restore_open_gate_playback.py,
            restore_gui_open_gate.py, cst_open_gate.py --restore;
            then a power cycle
  status    what is installed, and what to do next. Writes nothing on /system.

Power cycles. The script never waits for the camera to restart. When one is
needed it stops with exit code 10 and says so. Power-cycle the camera and run
the same command again: it continues from the camera's state. A camera that
has never been modded needs three runs of `install` and two power cycles.

Stay at the camera during `install`: steps 4 and 5 restart the camera
service and ask you to confirm the picture on the touchscreen (3 minutes per
question; no answer puts that step's files back).

Display desqueeze. `install` does not start while display desqueeze is on
(on one camera, with it on, the camera service restarted at the autofocus
check; the cause is not known). It reads the camera's saved setting, and
each install step reads it again before its changes. If the setting cannot
be read, `install` asks you once. `restore` shows it but never stops for it.

Recording open gate to a CFexpress card also needs the CFexpress unlock
(apply_config_mod.py), a separate mod this script never installs or removes.
Open gate is ProRes RAW only, and without the unlock the camera records
ProRes RAW only to a DJI PROSSD (open gate on a PROSSD has not been tested).

Every command needs a session with the camera, like every script here. The
first run after each power cycle writes one byte of kernel memory, only on
the kernel of firmware 01.05.1802, to set SELinux to permissive until the
camera is powered off. Earlier versions also stored persist.adb.tcp.port=5555
on /data. It has no effect on this firmware and is left as it is.

Exit codes:
    0  done (install complete, restore complete, or status shown)
    1  refused, or a step failed; every file on the camera is a complete
       stock or new file and each component is consistent. Also a restore
       that found the sensor conf in a layout it does not know: the other
       parts are stock, the conf is left as it is
    2  usage, or --experimental missing
    3  a component is in a mixed or unknown state: do NOT power-cycle; read
       the status printed above and run the named restore
   10  power-cycle the camera, then run the same command again
  130  interrupted; the step that was running rolled back

Usage:
  sudo $(which python3) scripts/open_gate.py status
  sudo $(which python3) scripts/open_gate.py install --experimental
  sudo $(which python3) scripts/open_gate.py restore
"""
import argparse
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import mod_common
from mod_common import adb_shell

# Read-only use: constants and pure functions that say what "stock" and
# "installed" mean for each component, so this script cannot disagree with
# the scripts that do the work.
import apply_gui_open_gate as gui
import apply_open_gate_playback as pb
import apply_open_gate_af as af
import cst_open_gate as cst
import prepare_camera

EXIT_POWER_CYCLE = 10
EXPECTED_BUILD = pb.EXPECTED_BUILD

# Written after this script moved the sensor modes: the kernel's ID of that
# boot. While it equals the current boot's ID the camera has not been
# power-cycled since. "confirmed" means the user said it has been.
MARKER = "/data/open_gate_modes_moved.boot_id"
BOOT_ID = "/proc/sys/kernel/random/boot_id"

STEP_SCRIPTS = {
    "prepare": "prepare_camera.py",
    "modes": "cst_open_gate.py",
    "gui": "apply_gui_open_gate.py",
    "playback": "apply_open_gate_playback.py",
    "af": "apply_open_gate_af.py",
    "restore-af": "restore_open_gate_af.py",
    "restore-playback": "restore_open_gate_playback.py",
    "restore-gui": "restore_gui_open_gate.py",
    "restore-modes": "cst_open_gate.py",
}
# cst_open_gate.py has no --tetherkit-bin option.
NO_TETHERKIT_OPTION = ("modes", "restore-modes")
# The steps that check display desqueeze themselves (mod_common
# .check_desqueeze_for_apply). They get DESQUEEZE_CONFIRMED_OPTION when the
# user confirmed at the start of this install that the setting is off.
DESQUEEZE_STEPS = ("modes", "gui", "playback", "af")


# --- Reading the camera (no writes) -----------------------------------------

def _summary(states):
    """One word for a component made of several files."""
    if any(s == "unknown" for s in states):
        return "unknown"
    if all(s == "stock" for s in states):
        return "stock"
    if all(s == "new" for s in states):
        return "installed"
    return "mixed"


def read_state():
    """The state of every component. Read-only. Returns a dict."""
    st = {}
    rc, build = adb_shell("getprop ro.build.display.id")
    st["build"] = build.strip() if rc == 0 else ""
    st["build_ok"] = st["build"] == EXPECTED_BUILD
    st["access"], st["access_detail"] = mod_common.system_access_state()
    st["system_mount"] = mod_common.system_mount_mode()

    # The sensor head: the camera service's own link, with its log as a
    # second opinion that can only make the reading less certain.
    head, target = mod_common.mounted_head()
    opinion = mod_common.head_log_opinion()
    st["head_evidence"] = (f"{mod_common.HEAD_LINK} -> {target or 'unreadable'}; service log: "
                           + {"6k": "names the IMX410", "8k": "names the IMX366",
                              "both": "names both sensors", "": "names no sensor"}[opinion])
    st["head_link"] = head                  # what the link alone says
    if head in ("6k", "8k") and opinion not in ("", head):
        head = "unknown"
    st["head"] = head

    # The CFexpress unlock (a separate mod; shown, never changed).
    def count(value):
        rc, out = adb_shell(
            f"grep -c 'security_verify_enable={value}' {mod_common.CONF_PATH}")
        return rc == 0 and out.strip() not in ("", "0")
    st["cf_config"] = "on" if count("0") else ("off" if count("1") else "unknown")
    # The retired binary mod, by the library's SHA256: the patched pin is "on"
    # and the stock pin "off" on any build. Anything else is "other" (or
    # "unknown" if unreadable) on the build the pins are for, and "not
    # checked" on another build, where the stock file is not known.
    sha = mod_common._adb_sha256(mod_common.LIB_PATH)
    if sha == mod_common.LIB_PATCHED_SHA256:
        st["cf_library"] = "on"
    elif sha == mod_common.LIB_STOCK_SHA256:
        st["cf_library"] = "off"
    elif st["build_ok"]:
        st["cf_library"] = "other" if sha else "unknown"
    else:
        st["cf_library"] = "not checked"

    conf = mod_common.adb_pull_bytes(cst.IMX410_CONF_PATH, "Read sensor conf")
    st["modes"] = cst.conf_state(conf) if conf is not None else "unknown"
    rc, marker = adb_shell(f"cat {MARKER} 2>/dev/null")
    marker = marker.strip() if rc == 0 else ""
    rc, boot = adb_shell(f"cat {BOOT_ID}")
    boot = boot.strip() if rc == 0 else ""
    if st["modes"] != "moved":
        st["modes_pending"] = "no"
    elif not marker or not boot:
        st["modes_pending"] = "unknown"
    else:
        st["modes_pending"] = "yes" if marker == boot else "no"

    sha = gui.remote_sha256(gui.GUI_PATH)
    st["gui"] = {gui.STOCK_SHA256: "stock", gui.G6_SHA256: "g6"}.get(
        sha, "other" if sha else "unknown")
    rc, pid = adb_shell("pidof dji_gui_lcd", timeout=10)
    pid = pid.split()[0] if rc == 0 and pid.strip() else ""
    run_sha = gui.remote_sha256(f"/proc/{pid}/exe") if pid.isdigit() else None
    st["gui_running"] = {gui.STOCK_SHA256: "stock", gui.G6_SHA256: "g6"}.get(
        run_sha, "other" if run_sha else "not running")

    st["playback_files"] = [(t.name, t.remote_state()) for t in pb.make_targets()]
    st["playback"] = _summary([s for _, s in st["playback_files"]])

    hal = af.HalTarget().remote_state()
    conf_af = af.conf_af_state(conf) if conf is not None else "unknown"
    st["af_files"] = [("HAL library", hal), ("sensor conf lines", conf_af)]
    st["af"] = _summary([hal, conf_af])
    # The autofocus step accepts only a conf that is stock apart from its own
    # two lines and the mode move.
    st["af_conf_known"] = conf is not None and af.conf_is_known(conf)

    # (state, ratio, detail): 'off', 'on' or 'unknown'.
    st["desqueeze"] = mod_common.read_display_desqueeze()
    return st


def next_action(st):
    """One sentence: what to do next for a complete open-gate install."""
    me = "sudo $(which python3) scripts/open_gate.py"
    if not st["build_ok"]:
        return "Nothing: this firmware build is not supported."
    if st.get("head") == "8k":
        return ("Nothing to install with the X9-8K head: open gate here is for the X9-6K "
                f"head. To remove installed parts: {me} restore")
    if st["playback"] in ("mixed", "unknown") or st["af"] in ("mixed", "unknown"):
        return (f"Do NOT power-cycle. A component is {'mixed' if 'mixed' in (st['playback'], st['af']) else 'unknown'}: "
                f"run {me} restore (or {me} install --experimental to finish it).")
    if st["access"] == "power-cycle-pending" or st["modes_pending"] == "yes":
        return f"Power-cycle the camera, then run {me} install --experimental"
    if st["access"] == "unknown":
        return ("Stop: the system partition is not in a known state. To see it: "
                f"{mod_common.PREPARE_COMMAND} --status")
    if st["modes"] == "unknown":
        others = (st["gui"], st["playback"], st["af"]) != ("stock", "stock", "stock")
        return ("Stop: the sensor conf is not in a layout cst_open_gate.py knows, and no "
                "script here moves the sensor modes in it."
                + (f" To put back the other open-gate parts: {me} restore" if others else ""))
    if st["gui"] in ("other", "unknown"):
        return f"The GUI is not stock and not g6: run {me} restore first, then install."
    done = (st["access"] == "ready" and st["modes"] == "moved" and st["gui"] == "g6"
            and st["playback"] == "installed" and st["af"] == "installed")
    if done:
        return "Complete. Nothing to do."
    if st["desqueeze"][0] == "on":
        return (f"Turn off display desqueeze, wait {mod_common.DESQUEEZE_WAIT_S} seconds, "
                f"then run {me} install --experimental")
    return f"Run {me} install --experimental"


def print_state(st):
    d = st["access_detail"]
    print("\n" + "=" * 64)
    print("OPEN GATE STATUS")
    print("=" * 64)
    print(f"Firmware build     {'OK' if st['build_ok'] else 'NOT SUPPORTED'}  ({st['build'] or 'unreadable'})")
    print(f"Sensor head        {mod_common.HEAD_TEXT[st['head']]}")
    print(f"     {st['head_evidence']}")
    if st["head"] == "8k":
        print("     Open gate here is for the X9-6K head only. Installed open-gate files")
        print("     apply to the 6K head and are inactive with this head.")
    print(f"System access      {prepare_camera.STATE_TEXT[st['access']]}"
          f"{'  [' + d['device'] + ']' if d['device'] else ''}")
    if st["system_mount"] == "ro":
        print("     /system is mounted read-only")
    elif st["system_mount"] == "rw":
        print("     /system is mounted READ-WRITE (a script did not finish, or something "
              "else remounted it)")
    print(f"1 Sensor modes     {st['modes']}"
          + {"yes": "  - power cycle PENDING", "unknown": "  - power cycle since the move: not known",
             "no": ""}[st["modes_pending"]])
    print(f"2 GUI              installed file: {st['gui']};  running: {st['gui_running']}")
    print(f"3 Playback fix     {st['playback']}"
          + "".join(f"\n     {n}: {s}" for n, s in st["playback_files"]
                    if st["playback"] in ("mixed", "unknown")))
    print(f"4 Autofocus fix    {st['af']}"
          + "".join(f"\n     {n}: {s}" for n, s in st["af_files"]
                    if st["af"] in ("mixed", "unknown")))
    dq_state, _, dq_detail = st["desqueeze"]
    print("Display desqueeze  " + {
        "off": "off",
        "on": f"ON ({dq_detail}) - the install does not start while it is on",
        "unknown": f"not read\n     {dq_detail}"}[dq_state])
    lib = st["cf_library"]
    if lib == "on":
        print(f"CFexpress unlock   config mod: {st['cf_config']};  retired library mod: on"
              "   (separate mods, not managed here)")
    else:
        print(f"CFexpress unlock   config mod: {st['cf_config']}   (separate mod, not managed here)")
        if lib == "other":
            print("     The library the retired binary mod patched is not the stock file.")
        elif lib == "unknown":
            print("     The library the retired binary mod patched could not be read.")
    if st["cf_config"] != "on" and st["cf_library"] != "on":
        print("     Without it, ProRes RAW (and so open gate) records only to a DJI")
        print("     PROSSD, not to a CFexpress card. Open gate on a PROSSD is untested.")
    print(f"\nNext: {next_action(st)}")


def must_not_power_cycle(st):
    """True if some component is in a state that a power cycle should not meet."""
    odd_magic = (st["access"] == "unknown" and st["access_detail"]["magic"] not in
                 ("", mod_common.VOFF_HEX, mod_common.VERITY_ACTIVE_HEX))
    return (st["playback"] in ("mixed", "unknown") or st["af"] in ("mixed", "unknown")
            or st["gui"] == "unknown" or odd_magic)


# --- Running a step ---------------------------------------------------------

_signals_seen = []


def _note_signal(signum, frame):
    _signals_seen.append(signum)


def run_child(script, argv):
    """Run one per-step script as its own program. Replaced in offline tests.

    Input and output are inherited, not piped: the script's questions go to
    the user's terminal and its answers come from there.
    """
    cmd = [sys.executable] + (["-I"] if sys.flags.isolated else [])
    return subprocess.call(cmd + [str(SCRIPTS / script)] + list(argv))


def run_step(step, extra, args, title):
    """Run a step and return its exit code.

    While it runs this script holds no network link (each script starts its
    own), reads nothing from the terminal, and only takes note of Ctrl-C, a
    closed terminal or a kill: the step receives them too and must be left to
    finish its own rollback. The handler is a function, not "ignore", so the
    step itself starts with the normal signal behaviour.
    """
    argv = list(extra)
    if args.port:
        argv += ["--port", args.port]
    if args.verbose:
        argv += ["--verbose"]
    if args.tetherkit_bin and step not in NO_TETHERKIT_OPTION:
        argv += ["--tetherkit-bin", args.tetherkit_bin]
    if step in DESQUEEZE_STEPS and getattr(args, "desqueeze_confirmed", False):
        argv += [mod_common.DESQUEEZE_CONFIRMED_OPTION]
    script = STEP_SCRIPTS[step]
    print("\n" + "#" * 64)
    print(f"# {title}")
    print(f"# running: {script} {' '.join(argv)}")
    print("#" * 64, flush=True)
    mod_common._cleanup_tetherkit()
    old = mod_common.get_signals()
    mod_common.set_signals(_note_signal)
    try:
        rc = run_child(script, argv)
    finally:
        mod_common.restore_signals(old)
    print(f"\n# {script} ended with exit code {rc}", flush=True)
    return rc


def reconnect(args):
    print("\n[*] Reconnecting to read the camera's state...")
    return mod_common.start_session(args, quiet_env=True)


def after_failure(args, what, rc):
    """A step ended non-zero (or a signal was seen). Decide from the camera."""
    print(f"\nSTOPPED: {what} (exit code {rc}).")
    if not reconnect(args):
        print("The camera's state could not be read again.")
        print("Do NOT power-cycle until this command runs and says it is safe:")
        print("  sudo $(which python3) scripts/open_gate.py status")
        return 3
    st = read_state()
    print_state(st)
    if rc == 3 or must_not_power_cycle(st):
        print("\nDo NOT power-cycle the camera in this state. See 'Next' above.")
        return 3
    print("\nEvery component above is consistent (complete stock or complete new files).")
    print("Steps that finished before this one stay installed.")
    return 130 if rc == 130 or _signals_seen else 1


def stop_for_power_cycle(command):
    print("\n" + "=" * 64)
    print("POWER-CYCLE THE CAMERA NOW")
    print("=" * 64)
    print("Then run the same command again; it continues from here:")
    print(f"  sudo $(which python3) scripts/open_gate.py {command}")
    return EXIT_POWER_CYCLE


# --- install ----------------------------------------------------------------

def nothing_to_install(st, args):
    """True if install would only show OPEN GATE ALREADY INSTALLED."""
    return (st["access"] == "ready" and st["modes"] == "moved"
            and st["modes_pending"] != "yes"
            and st["gui"] == "g6" and st["gui_running"] == "g6"
            and (args.without_playback or st["playback"] == "installed")
            and (args.without_af or st["af"] == "installed"))


def desqueeze_allows_install(st, args):
    """Before the first step. On: refuse. Not read: ask once; a yes is given
    to the steps (DESQUEEZE_CONFIRMED_OPTION), which still refuse a value
    they read as on."""
    state, _, detail = st["desqueeze"]
    if state == "off":
        return True
    print()
    if state == "on":
        mod_common.print_desqueeze_refusal(detail)
        return False
    print(f"Display desqueeze: not read - {detail}.")
    if mod_common.ask_yes(mod_common.DESQUEEZE_QUESTION):
        args.desqueeze_confirmed = True
        return True
    print("ERROR: display desqueeze was not confirmed off. Nothing was changed.")
    print(f"  Turn off display desqueeze, wait {mod_common.DESQUEEZE_WAIT_S} seconds, "
          "then run the command again.")
    return False


def install(args):
    st = read_state()
    print_state(st)
    if not st["build_ok"]:
        print("\nERROR: this firmware build is not the one open gate was made for.")
        print("The script changed no file. SELinux stays permissive until the camera")
        print("is powered off.")
        return 1
    if st["head"] == "8k" or st["head_link"] == "8k":
        # Also when the service log disagrees with the link: a link that names
        # the 8K head is never overridden by --assume-6k-head.
        print("\nERROR: the X9-8K head is mounted. Open gate here is for the X9-6K head only:")
        print("every file it installs is for the IMX410 sensor. Nothing was changed.")
        print("Open-gate files that are already installed apply to the 6K head and are")
        print("inactive with this head.")
        return 1
    if st["head"] != "6k":
        if not args.assume_6k_head:
            print("\nERROR: the mounted sensor head could not be confirmed as the X9-6K")
            print(f"({mod_common.HEAD_TEXT[st['head']]}; {st['head_evidence']}).")
            print("Nothing was changed. If the X9-6K head is mounted and the camera shows a")
            print("live picture, run again with --assume-6k-head.")
            return 1
        print("\nNOTE: the head could not be confirmed; continuing because of --assume-6k-head.")

    # Display desqueeze, before the first step (each step checks it again).
    # Not when nothing is left to install.
    if not nothing_to_install(st, args) and not desqueeze_allows_install(st, args):
        return 1

    # 1. System access.
    if st["access"] == "verity-active":
        rc = run_step("prepare", [], args,
                      "Step 1 of 5: prepare the camera (asks for your confirmation)")
        if rc == EXIT_POWER_CYCLE:
            reconnect(args)
            return stop_for_power_cycle("install --experimental")
        return after_failure(args, "the preparation did not complete", rc or 1)
    if st["access"] == "power-cycle-pending":
        print("\nThe camera is prepared, but has not been power-cycled since.")
        return stop_for_power_cycle("install --experimental")
    if st["access"] != "ready":
        print("\nERROR: the system partition is not in a known state. Nothing was changed.")
        return 3 if must_not_power_cycle(st) else 1

    # Everything that would make a later step refuse is checked before the
    # first step runs.
    problems = []
    if st["modes"] == "unknown":
        problems.append("the sensor conf does not have the layout cst_open_gate.py knows")
    if st["gui"] in ("other", "unknown"):
        problems.append("the GUI binary is neither stock nor the g6 set. Run "
                        "`sudo $(which python3) scripts/open_gate.py restore` first "
                        "(it returns any known set to "
                        "stock), with the camera in Full Frame or Super 35")
    if not args.without_playback and st["playback"] == "unknown":
        problems.append("a playback file is neither stock nor this fix's version")
    if not args.without_af and st["af"] == "unknown":
        problems.append("an autofocus file is neither stock nor this fix's version")
    elif (not args.without_af and st["af"] != "installed" and st["modes"] != "unknown"
          and not st["af_conf_known"]):
        problems.append("the sensor conf differs from the stock file in more than the "
                        "mode move, so the autofocus step would refuse it "
                        "(use --without-af to install the rest)")
    if problems:
        print("\nERROR: cannot install. Nothing was changed.")
        for p in problems:
            print(f"  - {p}")
        return 3 if must_not_power_cycle(st) else 1

    # 2. Sensor modes, then a power cycle.
    if st["modes"] == "stock":
        rc = run_step("modes", [], args, "Step 2 of 5: move the open-gate sensor modes")
        if rc != 0 or _signals_seen:
            return after_failure(args, "the sensor-mode step did not complete", rc or 130)
        if reconnect(args):
            adb_shell(f"cat {BOOT_ID} > {MARKER}")
        return stop_for_power_cycle("install --experimental")
    if st["modes_pending"] == "yes":
        print("\nThe sensor modes are moved, but the camera has not been power-cycled since.")
        return stop_for_power_cycle("install --experimental")
    if st["cf_config"] != "on" and st["cf_library"] != "on":
        print("\nNOTE: the CFexpress unlock is not installed. Open gate will be selectable,")
        print("but ProRes RAW then records only to a DJI PROSSD (untested with open gate).")
        print("To record to CFexpress, also run (before or after):")
        print("  sudo $(which python3) scripts/apply_config_mod.py")

    # 3 to 5.
    plan = []
    if st["gui"] == "stock" or (st["gui"] == "g6" and st["gui_running"] != "g6"):
        plan.append(("gui", ["--patch-set", gui.G6_PATCH_SET, "--experimental"],
                     "Step 3 of 5: GUI patch set g6 (no question; the screen restarts)"))
    if not args.without_playback and st["playback"] != "installed":
        plan.append(("playback", ["--experimental"],
                     "Step 4 of 5: playback fix (asks 1 question: is live view showing?)"))
    if not args.without_af and st["af"] != "installed":
        plan.append(("af", ["--experimental"],
                     "Step 5 of 5: autofocus fix (asks 2 questions: live view, then "
                     "the picture after you select Open Gate)"))
    if st["modes_pending"] == "unknown" and any(step == "af" for step, _, _ in plan):
        # The modes were moved by cst_open_gate.py directly, so this script
        # cannot tell. Only the autofocus step depends on it, and a wrong
        # answer is not dangerous: that step would ask for Open Gate, which
        # the camera would not offer yet, and would put its files back.
        if not mod_common.ask_yes([
                "The open-gate sensor modes are already moved, by an earlier run of",
                "cst_open_gate.py. The camera loads them at power-on.",
                "Has the camera been power-cycled since they were moved?"]):
            return stop_for_power_cycle("install --experimental")
        adb_shell(f"echo confirmed > {MARKER}")
    if plan:
        print("\nThe camera must not be recording or playing a clip. Stay at the camera:")
        print("each question waits 3 minutes, and no answer puts that step's files back.")
    for step, extra, title in plan:
        rc = run_step(step, extra, args, title)
        if rc != 0 or _signals_seen:
            return after_failure(args, f"the {step} step did not complete", rc or 130)

    if plan and not reconnect(args):
        print("The steps completed, but the camera's state could not be read again.")
        return 1
    st = read_state() if plan else st
    if plan:
        print_state(st)
    complete = (st["gui"] == "g6" and (args.without_playback or st["playback"] == "installed")
                and (args.without_af or st["af"] == "installed"))
    if not complete:
        print("\nERROR: the steps ended without error, but the state above is not complete.")
        return 3 if must_not_power_cycle(st) else 1

    print("\n" + "=" * 64)
    print("OPEN GATE INSTALLED" if plan else "OPEN GATE ALREADY INSTALLED - nothing was changed")
    print("=" * 64)
    if args.without_playback:
        print("Without the playback fix: opening an open-gate clip on the camera")
        print("restarts the camera service.")
    if args.without_af:
        print("Without the autofocus fix: LiDAR autofocus does not work in open gate.")
    if plan:
        print("Before you power-cycle, check on the camera:")
        print("  1. The touchscreen works; Open Gate is the first image-area row.")
        print("  2. A Full Frame clip plays; an open-gate clip plays as a 3:2 picture.")
        print("  3. Autofocus works in Open Gate and in Full Frame.")
        print("If one fails: sudo $(which python3) scripts/open_gate.py restore")
    return 0


# --- restore ----------------------------------------------------------------

# The sensor conf when cst_open_gate.py does not know its layout (modes
# "unknown"): a conf edited outside these scripts. No step moves the modes in
# such a conf (cst_open_gate.py --restore leaves it alone), so open gate cannot
# be called removed. The autofocus restore still sets back its own two lines
# in it, if they are installed (restore_open_gate_af.restore_conf).
CONF_UNKNOWN = [
    f"The sensor conf ({cst.IMX410_CONF_PATH}) is not in a layout that",
    "cst_open_gate.py knows. The restore does not move the sensor modes in it",
    "(in that file, it sets back at most the two autofocus lines). The",
    "open-gate modes can still be in the mode list that the camera loads.",
]


def conf_left_alone(changed):
    """End of a restore that found the sensor conf in an unknown layout, with
    the autofocus, playback and GUI files stock (the caller checked them).
    Exit code 1: open gate is not known to be removed."""
    print("\n" + "=" * 64)
    print("OPEN GATE NOT FULLY REMOVED - THE SENSOR MODES WERE LEFT AS THEY ARE")
    print("=" * 64)
    print("The autofocus, playback and GUI files are DJI files.")
    for line in CONF_UNKNOWN:
        print(line)
    if changed:
        # Each restore step restarts the program that loads its files (the
        # camera service, or the touchscreen program), and nothing moved the
        # modes, which the camera loads at power-on.
        print("This run needs no power cycle: each restore step restarted the program")
        print("that loads its files, and the run did not move the sensor modes.")
    else:
        print("This run changed no file.")
    print("No script here moves the sensor modes in a conf in that layout.")
    return 1


def restore(args):
    st = read_state()
    print_state(st)
    plan = []
    if st["af"] != "stock":
        plan.append(("restore-af", [], "Restore 1 of 4: autofocus fix"))
    if st["playback"] != "stock":
        plan.append(("restore-playback", [], "Restore 2 of 4: playback fix"))
    if st["gui"] != "stock":
        plan.append(("restore-gui", [], "Restore 3 of 4: stock GUI"))
    if st["modes"] == "moved":
        plan.append(("restore-modes", ["--restore"], "Restore 4 of 4: sensor modes"))

    if not plan:
        adb_shell(f"rm -f {MARKER}")
        if st["modes"] == "unknown":
            return conf_left_alone(changed=False)
        print("\nNothing to restore: no open-gate component is installed.")
        return 0
    if st["modes"] == "unknown":
        print("\nNOTE:")
        for line in CONF_UNKNOWN:
            print(f"  {line}")
    if st["access"] != "ready":
        print("\nERROR: /system cannot be made writable on this boot "
              f"({prepare_camera.STATE_TEXT[st['access']]}).")
        print("Nothing was changed.")
        return 3 if must_not_power_cycle(st) else 1
    if not mod_common.ask_yes([
            "The restore restarts the GUI and the camera service.",
            "Is the camera in Full Frame or Super 35 (NOT Open Gate), and not",
            "recording or playing a clip?"]):
        print("Not confirmed. Nothing was changed.")
        return 1

    # Stops at the first step that fails: its message says what to do, and the
    # steps after it have not been touched.
    for step, extra, title in plan:
        rc = run_step(step, extra, args, title)
        if rc != 0 or _signals_seen:
            return after_failure(args, f"{STEP_SCRIPTS[step]} did not complete", rc or 130)

    if not reconnect(args):
        print("The restores completed, but the camera's state could not be read again.")
        return 1
    st = read_state()
    print_state(st)
    stock = (st["af"] == "stock" and st["playback"] == "stock" and st["gui"] == "stock"
             and st["modes"] in ("stock", "unknown"))
    if not stock:
        print("\nERROR: the restores ended without error, but not everything is stock.")
        return 3 if must_not_power_cycle(st) else 1
    adb_shell(f"rm -f {MARKER}")
    if st["modes"] == "unknown":
        return conf_left_alone(changed=True)
    print("\n" + "=" * 64)
    print("OPEN GATE REMOVED - POWER-CYCLE THE CAMERA NOW")
    print("=" * 64)
    print("The camera loads the restored mode list at power-on.")
    print("Not changed: the camera's preparation (VOFF), the CFexpress unlock, and")
    print("the backup copies under /data.")
    return 0


# --- main -------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Open gate on the X9-6K: status, install, restore")
    parser.add_argument("command", choices=["status", "install", "restore"])
    parser.add_argument("--experimental", action="store_true",
                        help="Required for install: the steps are experimental")
    parser.add_argument("--without-playback", action="store_true",
                        help="install: skip the playback fix")
    parser.add_argument("--without-af", action="store_true",
                        help="install: skip the autofocus fix")
    parser.add_argument("--assume-6k-head", action="store_true",
                        help="install: continue when the sensor head cannot be "
                             "determined (never overrides a detected X9-8K head)")
    mod_common.add_session_arguments(parser)
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose
    args.desqueeze_confirmed = False
    del _signals_seen[:]

    if args.command == "install" and not args.experimental:
        print("Open gate is experimental: it has been verified on one camera only")
        print("(X9-6K, firmware 01.05.1802). Read 'Open gate' in the instructions, then")
        print("pass --experimental. To see the camera's state first:")
        print("  sudo $(which python3) scripts/open_gate.py status")
        return 2
    if args.command != "install" and (args.without_playback or args.without_af):
        parser.error("--without-playback and --without-af apply only to install")
    if args.command != "install" and args.assume_6k_head:
        parser.error("--assume-6k-head applies only to install")
    mod_common.require_root()            # the children inherit root

    log_path = mod_common.setup_logging(__file__)
    mod_common.safe_output()
    print(f"DJI Ronin 4D — Open gate: {args.command}")
    if log_path:
        print(f"Log file: {log_path}")
    if not mod_common.start_session(args):
        return 1

    if args.command == "status":
        print_state(read_state())
        print("\n(This run set SELinux to permissive until the camera is powered off.)")
        return 0
    if args.command == "install":
        return install(args)
    return restore(args)


if __name__ == "__main__":
    try:
        rc = main()
    except KeyboardInterrupt:
        print("\nAborted between steps. To see the state, run:")
        print("  sudo $(which python3) scripts/open_gate.py status")
        rc = 130
    except Exception as e:
        print(f"\nUnexpected error: {e}")
        rc = 1
    finally:
        if mod_common._log_file:
            print(f"\nLog saved: {mod_common._log_file.name}")
    sys.exit(rc)
