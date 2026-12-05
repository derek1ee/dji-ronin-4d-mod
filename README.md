# DJI Ronin 4D: CFexpress recording and open gate

These scripts change the software of a DJI Ronin 4D camera. They contain two mods:

- **CFexpress recording.** The camera records ProRes RAW, ProRes 4444 XQ and ProRes 422 HQ to a standard CFexpress Type B card. Without this mod, the camera records ProRes RAW, ProRes 4444 XQ and the high ProRes 422 HQ modes only to a DJI PROSSD.
- **Open gate (experimental).** You can select Open Gate in the image-area menu of the camera. The camera then records ProRes RAW at 6008x4016 (3:2). X9-6K head only.

You can install the two mods separately. To record open gate to a CFexpress card, you need both mods.

You run the scripts on a Mac. The Mac connects to the camera with a USB-C cable.

> [!WARNING]
> **Read this before you use the scripts.**
>
> - This project is not from DJI. DJI did not make, approve or endorse this project, and DJI does not support it.
> - This project is for educational purposes only.
> - You use the scripts at your own risk. The scripts change files in the camera software. A change to the camera software can make the camera stop working. It can also void your warranty.
> - The open-gate mod is experimental. It changes more files than the CFexpress mod, and the tests used only one camera.
> - The scripts are provided "as is", without a warranty of any kind, express or implied.
> - The authors are not liable for any damage or loss that comes from the use of the scripts. This includes damage to your camera, your computer or your data.
> - You are responsible for obeying the laws and agreements that apply to you and to your camera.
>
> Read [What the scripts change](#what-the-scripts-change) before you start.

## Contents

- [What the scripts do](#what-the-scripts-do)
- [Supported cameras and computers](#supported-cameras-and-computers)
- [What you need](#what-you-need)
- [Get the scripts](#get-the-scripts)
- [Step 1: Check your Mac](#step-1-check-your-mac)
- [Step 2: Apply the CFexpress mod](#step-2-apply-the-cfexpress-mod)
- [Remove the CFexpress mod](#remove-the-cfexpress-mod)
- [Open gate](#open-gate)
- [If a script fails](#if-a-script-fails)
- [Full rollback to stock](#full-rollback-to-stock)
- [Collect diagnostics](#collect-diagnostics)
- [Report a problem or a test result](#report-a-problem-or-a-test-result)
- [What the scripts change](#what-the-scripts-change)
- [Options](#options)
- [License](#license)

## What the scripts do

| Script | What it does |
|---|---|
| `scripts/prepare_camera.py --check-mac` | Checks your Mac. It does not need the camera. |
| `scripts/prepare_camera.py` | Prepares the camera for the mods: it writes the VOFF marker (see [Step 2](#step-2-apply-the-cfexpress-mod)). It asks before it writes. `apply_config_mod.py` and `open_gate.py install` do this step themselves, so you do not need this command before them. |
| `scripts/prepare_camera.py --status` | Shows the firmware build and if the camera has the VOFF marker. It changes no system file on the camera. |
| `scripts/apply_config_mod.py` | Applies the CFexpress mod. It changes `security_verify_enable=1` to `security_verify_enable=0` in the camera file `/system/etc/plugins.conf`. |
| `scripts/restore_config_mod.py` | Removes the CFexpress mod. It changes the value back to `1`, which gives the original DJI file again. |
| `scripts/open_gate.py` | Shows the open-gate status, installs open gate and removes open gate. It runs the other open-gate scripts in `scripts/` one after the other. See [Open gate](#open-gate). |
| `scripts/collect_diagnostics.py` | Collects the logs of the camera and the state of each mod in one `.zip` file, for a problem report. It changes no system file on the camera. See [Collect diagnostics](#collect-diagnostics). |

All scripts in this table connect to the camera, except `prepare_camera.py --check-mac`. Start each command that connects to the camera with `sudo $(which python3)` (see [Get the scripts](#get-the-scripts)).

The apply script and the restore script of the CFexpress mod do these steps:

1. They start a USB network connection and a debug connection to the camera. The debug connection stays until you power-cycle the camera. On the first run after each power cycle, they also write one value in the kernel memory of the camera. This value sets SELinux to permissive until you power-cycle the camera. The scripts write this value only if the kernel is the kernel of firmware 01.05.1802.
2. They check the camera firmware and the file `plugins.conf`. They change the file only if it is exactly the DJI file or exactly the modded file. A SHA-256 checksum identifies each file. The only exception is the option `--replace-with-stock` (see [Options](#options)).
3. They copy the file to the camera's `/data` partition. The apply script also keeps a copy of the DJI file on your Mac.
4. They write the new file in one step. The camera never has a partly written file.
5. They restart the camera service and monitor it for 30 seconds. If the check fails after an apply, the script writes the original file back.
6. They set the system partition to read-only again.

The change stays when you power-cycle the camera. You do not run the script again after a restart.

## Supported cameras and computers

| Item | Supported | Tested |
|---|---|---|
| Camera | DJI Ronin 4D. Open gate: X9-6K head only. | X9-6K head, one camera. The X9-8K head is not tested. |
| Camera firmware | 01.05.1802 only | 01.05.1802 |
| Computer | Mac with macOS 13.3 or later | macOS 27.0 on Apple silicon. Intel Macs are not tested. |
| Python | Python 3 | Python 3.15 from Homebrew. With the Python 3.9 from Apple, the Mac check runs, but nobody tested it with a camera. |

On all other firmware versions, `apply_config_mod.py` and `open_gate.py install` stop before they change a file on the system partition. The scripts set SELinux to permissive only on the kernel of firmware 01.05.1802. On another kernel, each script stops before it changes a file. Windows and Linux are not supported.

## What you need

Install these items yourself:

1. The Xcode Command Line Tools. Run `xcode-select --install` in Terminal.
2. Homebrew. Follow the instructions on [brew.sh](https://brew.sh).
3. Python 3. Run `brew install python`.

The scripts install the other items. They ask you before they install:

| Item | Where it goes | Why |
|---|---|---|
| `adb` (Android Platform Tools) | Homebrew | Sends commands to the camera |
| pyserial 3.5 | `~/Library/Application Support/ronin4d-mod/pydeps` | Opens the camera's USB serial port. Your Python installation does not change. |
| TetherKit | `~/.local/bin/tetherkit-cli` | Makes the USB network connection to the camera |

The scripts build TetherKit from its source code at one specified version. To do this, they also install `cmake` and `libusb` from Homebrew. TetherKit is code from a third party, and the scripts run it as administrator (root).

You also need:

- A USB-C cable. Connect it to the camera body, not to the monitor.
- A CFexpress Type B card in the camera.
- A charged battery. Do not let the camera stop during a run.

## Get the scripts

Use one of these two methods.

With git:

```bash
git clone --branch mods --single-branch https://github.com/derek1ee/dji-ronin-4d-mod.git
cd dji-ronin-4d-mod
```

Without git:

1. On the GitHub page of this project, select the branch `mods`.
2. Click **Code**, then **Download ZIP**.
3. Unzip the file.
4. In Terminal, go to the folder that contains `README.md` and `scripts/`.

Run all commands in this file from that folder.

> [!IMPORTANT]
> Start each command that connects to the camera with `sudo $(which python3)`. For example:
>
> ```bash
> sudo $(which python3) scripts/prepare_camera.py --status
> ```
>
> Only the check of your Mac, `python3 scripts/prepare_camera.py --check-mac`, runs without `sudo`. If you start a camera command without `sudo`, the script stops before it sends a command to the camera. It shows the correct command.

## Step 1: Check your Mac

```bash
python3 scripts/prepare_camera.py --check-mac
```

This check does not need the camera or `sudo`. It does not change your Mac. For each missing item, it shows the command that installs it.

To install the missing items, add `--install`. The script asks you one time before it installs:

```bash
python3 scripts/prepare_camera.py --check-mac --install
```

When your Mac is ready, the check shows `This Mac has everything the scripts need.`

## Step 2: Apply the CFexpress mod

1. Start the camera. Wait until the live view shows.
2. In the camera menu, find the firmware version: the box **Firmware Version**. It must show `01.05.1802`. If it shows a different version, stop here. Do not run a script, also not `open_gate.py status`.
3. Make sure that the camera does not record or play back a clip.
4. Quit DJI Assistant and DJI Studio. These apps can block the camera's serial port.
5. Connect the USB-C cable to the camera body and to your Mac.
6. Run this command:

   ```bash
   sudo $(which python3) scripts/apply_config_mod.py
   ```

   `sudo` asks for your Mac password. The script needs administrator rights for the USB network connection. `$(which python3)` makes `sudo` use the same Python 3 as the check in Step 1.

7. Read the result:
   - `REBOOT REQUIRED`: this occurs on the first run on a camera. The script wrote the VOFF marker, 4 bytes on the system partition. With this marker, the camera does not check the system partition when it starts, so the camera accepts the changed file. Power-cycle the camera, wait for the live view, and do step 6 again.
   - `MOD APPLIED`: the script installed the mod.
   - `Config already set to 0. Mod is active.`: the mod was already on the camera. The script changed nothing.
   - Any other result: see [If a script fails](#if-a-script-fails).

A run takes less than 2 minutes. During the run, the live view disappears for some seconds, because the script restarts the camera service. The apply script asks no questions if your Mac has all items from [Step 1](#step-1-check-your-mac). If an item is missing, the script asks `Install now? [y/N]`. If you answer no, the script stops with exit code `1`.

To test the mod, select ProRes RAW, record a short clip to the CFexpress card, and play it back. After the mod, the camera shows the CFexpress card as "PROSSD". This is normal.

## Remove the CFexpress mod

Do steps 1 to 5 of [Step 2](#step-2-apply-the-cfexpress-mod). Then run this command:

```bash
sudo $(which python3) scripts/restore_config_mod.py
```

- `RESTORE COMPLETE`: the camera has the original DJI file again. ProRes RAW to CFexpress needs a PROSSD again.
- `Config already at stock value. Nothing to restore.`: the mod was not on the camera. The script changed nothing.
- `WARNING: the camera service did not pass the check on the stock file.`: the camera has the original DJI file again, but the camera service did not start correctly. Power-cycle the camera and make sure that the live view shows. Then [report the problem](#report-a-problem-or-a-test-result).

The restore does not remove the VOFF marker. To remove it, see [Full rollback to stock](#full-rollback-to-stock).

## Open gate

> [!IMPORTANT]
> Open gate is experimental. The tests used one camera with the X9-6K head. Read all of this section before you install open gate.

Open gate adds **Open Gate** to the image-area menu on the touchscreen, above Full Frame and Super 35. In Open Gate, the camera records ProRes RAW HQ at 6008x4016 (3:2), at 24.00 or 23.976 fps.

The mod has four parts. `open_gate.py` installs them in this sequence:

| Part | What it changes | Result |
|---|---|---|
| Sensor modes | `/system/etc/imx410_hg330.conf`. The script moves the two open-gate sensor modes of DJI into the list that the camera uses. | The camera can record open gate. |
| Touchscreen | `/system/bin/dji_gui_lcd`, the program of the touchscreen | Open Gate shows in the image-area menu. Open-gate clips show the label "6K(3:2)". |
| Playback fix | Three files of the camera service | Open-gate clips play back on the camera. |
| Autofocus fix | One file of the camera service and two lines of `imx410_hg330.conf` | LiDAR autofocus operates in Open Gate. |

Before each change, the scripts check the files. They refuse a file that they do not know. They keep a copy of each DJI file in `/data` on the camera and on your Mac.

To record open gate to a CFexpress card, you also need the [CFexpress mod](#step-2-apply-the-cfexpress-mod). You can install the two mods in either sequence. Without the CFexpress mod, the camera records ProRes RAW only to a DJI PROSSD. Nobody tested open gate on a PROSSD.

### Install open gate

1. Do steps 1 to 5 of [Step 2](#step-2-apply-the-cfexpress-mod).
2. Turn off display desqueeze on the camera. Then wait 15 seconds: the camera saves the setting approximately 10 seconds after a change. Keep display desqueeze off until the install ends. The scripts do not start the install while display desqueeze is on (see [Limits of open gate](#limits-of-open-gate)).
3. Run this command:

   ```bash
   sudo $(which python3) scripts/open_gate.py install --experimental
   ```

4. Read the result:
   - `POWER-CYCLE THE CAMERA NOW` (exit code `10`): power-cycle the camera, wait for the live view, and do step 3 again. The script continues from the state of the camera.
   - `OPEN GATE INSTALLED`: the script installed open gate. Do the checks in [Before the next power cycle](#before-the-next-power-cycle).
   - `OPEN GATE ALREADY INSTALLED - nothing was changed`: open gate was already on the camera.
   - Any other result: see [If a script fails](#if-a-script-fails).

The number of runs depends on the camera:

- A camera with the CFexpress mod: 2 runs and 1 power cycle.
- A camera with no mod: 3 runs and 2 power cycles. In the first run, the script asks before it writes the VOFF marker. Type `y` to continue. For the VOFF marker, see [Step 2](#step-2-apply-the-cfexpress-mod).

If the script cannot read the display desqueeze setting, it asks you at the start of each run: `Is display desqueeze off?` Look at the touchscreen. If display desqueeze is off, type `y` and Enter.

**Stay at the camera during the last run.** The script restarts the touchscreen and the camera service. Then it asks you questions about the camera:

1. `Is the live picture showing, as it normally does?` Look at the touchscreen. The script asks this question two times.
2. `Is the live picture showing in Open Gate?` Before you answer, set the image area to Open Gate on the camera. If the camera is already in Open Gate, select Full Frame, then Open Gate again.

Type `y` and Enter for yes. Each question waits 3 minutes. If you answer no or do not answer, the script removes the files of that part again and stops with exit code `1`. The parts that the script installed before stay installed. Run the install command again to continue, or [remove open gate](#remove-open-gate).

To see the state of the camera, run this command. It does not change the system partition:

```bash
sudo $(which python3) scripts/open_gate.py status
```

The last lines show each part and the display desqueeze setting. `Next:` shows what to do.

### Before the next power cycle

After the install, the next start is the first start with the new touchscreen program and with SELinux in enforcing mode. In this mode, the camera does all of its security checks. Before you power-cycle the camera, check these items:

1. The touchscreen operates. Open Gate is the first row in the image-area menu.
2. A Full Frame clip plays. An open-gate clip plays as a 3:2 picture.
3. Autofocus operates in Open Gate and in Full Frame.

If one item fails, do not power-cycle the camera. Set the image area to Full Frame and [remove open gate](#remove-open-gate).

### Use open gate

1. Open the image-area menu and select **Open Gate**. The camera shows a message with the changes. Accept the message.
2. The camera changes the codec to ProRes RAW. Select 24.00 or 23.976 fps.
3. Record.

The camera starts in the last image area that you used, also in Open Gate.

### Remove open gate

1. Do steps 1 to 5 of [Step 2](#step-2-apply-the-cfexpress-mod).
2. Set the image area to Full Frame or Super 35. Do not record or play back a clip.
3. Run this command:

   ```bash
   sudo $(which python3) scripts/open_gate.py restore
   ```

4. The script asks if the camera is in Full Frame or Super 35. Type `y` and Enter.
5. The script removes the four parts. It restarts the touchscreen and the camera service.
6. When the script shows `OPEN GATE REMOVED - POWER-CYCLE THE CAMERA NOW`, power-cycle the camera.

If `imx410_hg330.conf` has changes that the scripts do not know (for example, changes by hand), the script tells you before the question. Then it removes the other three parts. In `imx410_hg330.conf`, it sets back only the two lines of the autofocus fix, if they are installed. It does not move the sensor modes. It shows `OPEN GATE NOT FULLY REMOVED - THE SENSOR MODES WERE LEFT AS THEY ARE` and stops with exit code `1`. The open-gate sensor modes can stay in the mode list of the camera. This run does not need a power cycle. After this run, no script changes `imx410_hg330.conf`.

The restore does not remove the CFexpress mod, the VOFF marker or the copies of the DJI files in `/data`.

### If the touchscreen does not operate after a power cycle

Keep the camera on and connected. Run this command. It asks no questions:

```bash
sudo $(which python3) scripts/restore_gui_open_gate.py
```

The script installs the DJI touchscreen program again. Then run these three commands to remove the other parts, and power-cycle the camera:

```bash
sudo $(which python3) scripts/restore_open_gate_af.py
sudo $(which python3) scripts/restore_open_gate_playback.py
sudo $(which python3) scripts/cst_open_gate.py --restore
```

If the camera is in Open Gate, do not change the image area, the codec or the frame rate before these commands. The DJI touchscreen program can stop in Open Gate. After the power cycle, the camera is expected to use a supported image area. Nobody tested this.

Nobody tested this procedure on a camera with a touchscreen that did not start. Each of these scripts ran only on a camera with a touchscreen that operates.

Then [report the problem](#report-a-problem-or-a-test-result).

### Last resort: DJI Assistant

If the scripts cannot connect to the camera, DJI Assistant is the last resort. Know these facts before you use it:

- **What the scripts change.** The scripts do not change the bootloader, the boot images, the recovery image or the boot settings (UNRD). Of the two system partitions, they write only to the partition that the camera uses as `/system`. They do not write to the other system partition. They also write files to `/data` (see [What the scripts change](#what-the-scripts-change)). During a change, they also make temporary files on the system partition. They rename each one into place or remove it. On the system partition, they change only these items:
  - `/system/etc/plugins.conf` (CFexpress mod)
  - `/system/etc/imx410_hg330.conf` (sensor modes and the autofocus fix)
  - `/system/bin/dji_gui_lcd`, and the link `/system/bin/dji_gui_lcd.stock` to the DJI file while the patched file is installed
  - `/system/etc/iq/hg330_imx410_config.bin`, `/system/lib64/camera/plugins/stream_group/libdcam_stream_group.so` and `/system/lib64/libOmxVideoGdcPyramidGen.so` (playback fix)
  - `/system/lib64/camera/plugins/hal/libdcam_cam_info_e2_hg330_native.so` (autofocus fix)
  - `/system/etc/selinux/plat_service_contexts`, only with `cst_open_gate.py --cst` (not used by `open_gate.py`)
  - the VOFF marker (4 bytes)
- **DJI Assistant needs a camera that starts.** The camera must start far enough to connect to DJI Assistant. Nobody tested DJI Assistant on a camera whose camera service does not start.
- **Two system partitions.** The camera has two system partitions. The available data does not show which partition the camera uses after an installation. It also does not show that the camera changes to the other partition by itself when one fails.
- **One event, before these scripts.** On 2026-11-27, an older method (remove the file, then copy a new one) replaced the touchscreen program. After a power cycle, the touchscreen showed only the DJI logo. The probable cause was a wrong SELinux label on the new file. The camera itself operated: it replied on the USB network, and an `adb` command ran. A recovery with DJI Assistant reported success, but the camera stopped at the DJI logo again. An installation of a different version, then of 01.05.1802, repaired the camera. Both of these installations stopped at 74% the first time. The camera started again only after manual power cycles and some restarts by itself.
- **What an installation removes.** An installation of a different firmware version removes the mods and the VOFF marker. An installation of the same version does not remove them. No installation removes the files in `/data`.

### Limits of open gate

- **Codec:** ProRes RAW only. When you select Open Gate, the camera changes the codec to ProRes RAW. If your camera has no ProRes RAW licence, the camera is expected to refuse Open Gate. Nobody tested this. When you leave Open Gate, the camera does not set the previous codec again.
- **Frame rate:** 24.00 and 23.976 fps only. From a higher frame rate, the camera changes to 24.00. S&Q operates with sensor rates from 1 to 24 fps. The camera refuses higher frame rates in Open Gate with a DJI message.
- **Clips:** 6008x4016, ProRes RAW HQ.
- **Playback:** the camera shows the full 3:2 picture with black bars on the left and right, on the touchscreen and on HDMI. Nobody tested remote playback.
- **Autofocus:** LiDAR autofocus, AMF and tap to focus operate in Open Gate. Tap to focus operates only in the area that the LiDAR sees. With a 17 mm lens, this is approximately the middle 57% x 61% of the picture. This is the same in Full Frame. In AF mode, the focus-distance indicator does not change. This is the same without the mod.
- **Menus:** in Open Gate, the aspect-ratio item is gray, and the resolution shows "6K/3:2". The captions "Open Gate" and "36x24mm" are in English in all languages.
- **Display desqueeze (known issue):** turn off display desqueeze before you install open gate, and keep it off until the install ends. On one camera with display desqueeze on (1.33x), the camera service restarted one time during the autofocus check of the install. The script put the DJI autofocus files back. With display desqueeze off, the same install on that camera completed. Nobody knows yet if this restart can occur in normal use, with the autofocus fix installed and display desqueeze on. If the live picture stops or restarts in Open Gate while display desqueeze is on, run [Collect diagnostics](#collect-diagnostics) at once, before a power cycle. Then [report the problem](#report-a-problem-or-a-test-result). To remove only the autofocus fix, run `sudo $(which python3) scripts/restore_open_gate_af.py`. The install scripts read the setting, and they do not start while it is on. The restore scripts do not stop when it is on. For the first report, see [issue #1](https://github.com/derek1ee/dji-ronin-4d-mod/issues/1).
- **Cropped picture in Open Gate with display desqueeze on:** two users saw a cropped picture on the touchscreen in Open Gate with display desqueeze on, one at 1.5x and one at 1.33x. After they set a different factor and then their factor again, the touchscreen showed the full picture. If you see the crop, do the same. Display desqueeze applies only to the display, not to the recorded clip (read in the files of the camera). Nobody recorded a clip while the touchscreen showed the crop.
- **Frame guide in Open Gate with display desqueeze on:** the touchscreen program uses an area that is smaller than the picture for the frame guide (approximately 84% of the width and of the height of the picture). It shows a dark band at the left and at the right of that area. This was measured on one camera, also after a change of the factor. The exposure and focus aids and tap to focus possibly use the same smaller area. Nobody tested this.
- **X9-8K head:** the install refuses the X9-8K head. If you install open gate and then attach an X9-8K head, the Open Gate row is expected to show. The camera is expected to refuse the selection. Nobody tested this.

If you install only some parts, use `--without-playback` or `--without-af` (see [Options](#options)):

- Without the playback fix, the camera service restarts when you open an open-gate clip on the camera.
- Without the autofocus fix, LiDAR autofocus does not operate in Open Gate. When the camera starts in Open Gate, it can show the message "VIO data value on Z-Axis exceeds limits".

## If a script fails

> [!CAUTION]
> If a script tells you not to power-cycle (for example `Do NOT power-cycle`), do not stop the camera. Keep the cable connected. Run the command that the script shows. Then [report the problem](#report-a-problem-or-a-test-result). Do this for all exit codes.

Each script gives an exit code when it stops. To see the exit code, run `echo $?` immediately after the script.

If the output shows `NOT applied`, the script stopped after it started to change the camera. For example, the autofocus step of `open_gate.py install` shows `Fix NOT applied` when the camera does not pass its check. Then run [Collect diagnostics](#collect-diagnostics) at once: before you run another script, and before you power-cycle the camera. If the script tells you not to power-cycle, first do the steps in the caution above. Then [report the problem](#report-a-problem-or-a-test-result).

### Exit codes of the CFexpress scripts

| Exit code | Meaning | What to do |
|---|---|---|
| `0` | The script completed. This includes `REBOOT REQUIRED`. | If the result is `REBOOT REQUIRED`, power-cycle the camera and run the script again. |
| `1` | The script stopped before a change, or `plugins.conf` is the same as before the run. Read the line that starts with `ERROR`. | Use the table below. If the apply script says that the camera service did not pass the check, report the problem. |
| `3` | The script could not make sure that `plugins.conf` is correct. | Do not power-cycle the camera. Run `restore_config_mod.py`. Then report the problem. |

`prepare_camera.py` can also stop with exit code `10`. This means that it wrote the VOFF marker. Power-cycle the camera.

### Exit codes of open_gate.py

| Exit code | Meaning | What to do |
|---|---|---|
| `0` | The install, the restore or the status completed. | After an install, do the checks in [Before the next power cycle](#before-the-next-power-cycle). After a restore, power-cycle the camera. |
| `1` | The script refused, or a part failed. All files on the camera are complete DJI files or complete modded files. A restore also stops with `1` when it leaves a sensor conf that it does not know (`OPEN GATE NOT FULLY REMOVED`). | Read the last lines of the output and the line `Next:`. Remove the cause and run the command again, or [remove open gate](#remove-open-gate). |
| `2` | The command has an error, or `--experimental` is missing. | Fix the command. |
| `3` | A part is in an unknown state. | Do not power-cycle the camera. Do the step that `Next:` shows. Then report the problem. |
| `10` | The camera must restart. | Power-cycle the camera. Then run the same command again. |
| `130` | You stopped the script. The part that was in progress went back to its previous state. | Run `open_gate.py status`. |

### Problems and solutions

| Message | Cause | What to do |
|---|---|---|
| `this command must start with sudo $(which python3)` | The command did not start with `sudo $(which python3)`. The script stopped before it sent a command to the camera (exit code `1`). | Run the command that the script shows. A power cycle is not necessary. |
| `sudo: a terminal is required to read the password` or `sudo authentication failed` (earlier versions of the scripts) | The command did not start with `sudo $(which python3)`. The earlier versions did not stop. In the same run, they can also start the debug connection to the camera (SELinux permissive and `adb`, until the next power cycle). | Run the same command again, with `sudo $(which python3)` at the start. A power cycle is not necessary. If the failed run started the debug connection, the new run uses it and shows `ADB + SELinux permissive from previous session.` This is normal. |
| `Could not open: …` | DJI Assistant, DJI Studio or another app uses the serial port. | Quit the app. Run the script again. |
| `Debug bridge activation failed` | The camera was not ready, or the script used the wrong serial port. | Wait 10 seconds after the camera starts. Run the script again. If you have more than one serial device, use `--port` (see [Options](#options)). |
| `No new feth interface appeared after 15s` | An old TetherKit process is still active. | Run `sudo pkill tetherkit-cli`. Run the script again. |
| `Could not connect ADB` | The camera did not accept the command connection. | Power-cycle the camera. Run the script again. If the problem continues, report it. |
| `SELinux is Enforcing` | The debug connection did not complete. | Power-cycle the camera. Run the script again. |
| `this camera runs firmware build …` or `this firmware build is not the one open gate was made for` | The camera has a different firmware version. | The mods are not available for this firmware. The script changed no file. On a kernel that is not the kernel of firmware 01.05.1802, it also did not write kernel memory. |
| `OPEN GATE NOT FULLY REMOVED` | `imx410_hg330.conf` has changes that the scripts do not know. | The restore removed the other parts. After that, no script changes this file. Report the problem. |
| `plugins.conf has changes this script does not know` | Somebody changed the file by hand or with an older script. | Run `restore_config_mod.py --replace-with-stock`. Then run the apply script again. |
| `the camera service did not pass the check` | The camera service did not start correctly with the changed file. | The apply script wrote the original file back (exit code `1`). Report the problem. |
| `Backup failed. Aborting` | The `/data` partition on the camera is full, or the connection stopped. | Run the script again. If the problem continues, report it. |
| `the X9-8K head is mounted` | Open gate is for the X9-6K head only. | Nothing changed. |
| `display desqueeze is on` or `display desqueeze was not confirmed off` | Display desqueeze is on, or the script could not read the setting and you did not type `y`. The open-gate install scripts do not start while display desqueeze is on (see [Limits of open gate](#limits-of-open-gate)). | Nothing changed. Turn off display desqueeze on the camera. Wait 15 seconds. Then run the command again. |
| `the mounted sensor head could not be confirmed as the X9-6K` | The script could not identify the head. | Make sure that the X9-6K head is attached and that the live view shows. Then add `--assume-6k-head` to the install command. |

## Full rollback to stock

1. If open gate is installed, [remove open gate](#remove-open-gate).
2. Run `restore_config_mod.py` (see [Remove the CFexpress mod](#remove-the-cfexpress-mod)).

Some changes stay after the restores:

- **The VOFF marker.** No script removes it. To remove it, use DJI Assistant:
  1. Install a different firmware version.
  2. Install firmware 01.05.1802 again.

  This rewrites the system partition. A new installation of the same firmware version does not remove the marker.
- **Files in the camera's `/data` partition.** These are copies of the DJI files. Earlier versions of the scripts also stored the setting `persist.adb.tcp.port=5555`. The copies end in `.bak`, `.stock`, `.before_af`, `.meta`, `.stale` or `.found`. See [What the scripts change](#what-the-scripts-change). They do not change how the camera operates. A firmware installation does not remove them.
- **Files on your Mac.** Remove these items:
  - `~/Library/Application Support/ronin4d-mod/`
  - `~/.local/bin/tetherkit-cli` and `~/.local/bin/tetherkit-cli.build-info`
  - the folder of this project, with its `logs/` folder

  You can also remove the Homebrew packages: `brew uninstall android-platform-tools cmake libusb`.

## Collect diagnostics

Use this command when a script stopped with an error, or when the camera did something that you did not expect.

    sudo $(which python3) scripts/collect_diagnostics.py

- **When:** run it as soon as possible, and before a power cycle. The camera's logs hold only the last minutes.
- **After a power cycle:** the command is still useful. The camera's crash reports are expected to stay after a power cycle.
- **On the camera:** the command changes no system file on the camera. It starts the same session as the other scripts and then only reads. For the changes of that session, see the row for all scripts (SELinux and the `adb` connection) in [What the scripts change](#what-the-scripts-change). The command asks no question about the camera.
- **Firmware:** use the command only with firmware 01.05.1802, as the other scripts. On a kernel that is not the kernel of firmware 01.05.1802, the session does not write kernel memory. Then the command stops with exit code `1` and collects nothing.

It collects:

- the camera's logs and its crash reports
- the state of each mod (which files are DJI's and which are the mod's)
- some settings: display desqueeze, video format, focus mode and the name of the lens profile
- the camera's clock, the processes and the free space

At the end, the command shows the path of one `.zip` file in the folder `logs/`. Send this file.

> [!IMPORTANT]
> The camera's logs contain serial numbers (camera, sensor and lens) and a key (`wifi_key`) that can be the camera's Wi-Fi key. They can contain network names. The script replaces the values that it finds with marks like `<removed:serial>` and `<removed:key>`. The `.zip` file also contains a copy of the script's usual log (`run_log.txt`). In this copy, the script replaces your Mac user name and the path of your home folder. The file `REMOVED_VALUES.txt` lists what kind of value it replaced and how many. The script cannot find every value. The name of the lens profile is a name that you typed, and it stays. Read the files before you send them. Send them privately, not on a public issue.

The script also writes its usual log, `logs/collect_diagnostics_<date>_<time>.log`. The script does not show this name. This log is the same kind of log as the log of each other script (see [Report a problem or a test result](#report-a-problem-or-a-test-result)). It does not contain the camera's own logs. Do not send it in place of the `.zip` file.

Exit codes:

| Code | Meaning |
|---|---|
| `0` | The `.zip` file was written. If some items show `FAILED`, send the file as it is. The list in `CONTENTS.txt` shows what is absent. |
| `1` | The script could not connect to the camera, or could not save the files. Also when the command did not start with `sudo`: then the script sent nothing to the camera. |
| `130` | You stopped the script. The files that it had read are saved. |

Option: `--perf-trace` also copies the camera's two newest trace files (up to 32 MB). These files are binary. The script cannot remove serial numbers from them. Use this option only when you are asked to.

## Report a problem or a test result

Each run writes a log file to the folder `logs/` in this project. The script shows the log file name at the start and at the end of the run. `open_gate.py` writes one log, and each script that it runs writes one more log.

**Read the log before you send it.** The log contains:

- your Mac user name and the path of your home folder
- the paths of Python, `adb`, TetherKit and this project
- the serial port names
- the camera model and firmware build
- the output of the commands on the camera
- if the command connection failed: network data from your Mac, which includes the hardware (MAC) address of the camera's USB network connection

The log does not contain the serial number of the camera. You can replace your user name in the log before you send it.

`collect_diagnostics.py` is different. It reads the camera's own logs. These logs contain serial numbers (camera, sensor and lens) and a key that can be the camera's Wi-Fi key. The script replaces the values that it finds, and saves the result in a `.zip` file. It cannot find every value. See [Collect diagnostics](#collect-diagnostics). The usual log of that script is the same kind of log as the log of each other script.

Send this data:

1. The log file of each run. If the camera or a script did something that you did not expect, also the `.zip` file from [Collect diagnostics](#collect-diagnostics). Do not attach the `.zip` file to an issue.
2. The camera head (X9-6K or X9-8K) and the firmware version.
3. The macOS version and the Mac model.
4. The commands that you ran, and the exit code of each run.
5. What the camera showed. For a test result, include the image area, format, resolution and frame rate that you recorded.

To send the data, open an issue on the GitHub page of this project.

Do not attach the `.zip` file of `collect_diagnostics.py` to an issue: an issue is public. Write in the issue that you have the file, and ask how to send it.

## What the scripts change

### On the camera

| Change | Script | How long it stays |
|---|---|---|
| One line in `/system/etc/plugins.conf` | CFexpress mod | Until you run `restore_config_mod.py` |
| `/system/etc/imx410_hg330.conf` (sensor modes, and two lines for the autofocus fix) | Open gate | Until you remove open gate |
| `/system/bin/dji_gui_lcd` (the touchscreen program) | Open gate | Until you remove open gate |
| Three files for the playback fix and one file for the autofocus fix, in `/system` | Open gate | Until you remove open gate |
| The VOFF marker on the system partition (4 bytes) | Both mods | Until a firmware installation that changes the version |
| Copies of the DJI files in `/data`. The largest is the touchscreen program (35 MB). | Both mods | No script removes them. A firmware installation does not remove them. |
| The small file `/data/open_gate_modes_moved.boot_id`. With this file, the script knows if you power-cycled the camera after the sensor-mode step. | Open gate | Until you run `open_gate.py restore` |
| The setting `persist.adb.tcp.port=5555` in `/data`. It has no effect. | Earlier versions of all scripts. This version does not set it. | No script removes it. A firmware installation does not remove it. |
| SELinux in permissive mode (one value in kernel memory, only on the kernel of firmware 01.05.1802), and an `adb` command connection with root access over the USB network | All scripts | Until you power-cycle the camera |

### On your Mac

| Change | Where |
|---|---|
| Log files | `logs/` in this project |
| Diagnostics folders and `.zip` files, when you run `collect_diagnostics.py` | `logs/` in this project |
| Copies of the DJI files that the scripts change (approximately 40 MB with open gate) | `~/Library/Application Support/ronin4d-mod/backups/` |
| pyserial | `~/Library/Application Support/ronin4d-mod/pydeps/` |
| TetherKit | `~/.local/bin/tetherkit-cli` and `~/.local/bin/tetherkit-cli.build-info` |
| `adb`, `cmake` and `libusb`, if the scripts installed them | Homebrew |
| A network interface for the camera (`feth`, address `192.168.42.1`) | Only while a script runs |

The copies on your Mac are only for you. Do not publish them.

## Options

| Option | Scripts | What it does |
|---|---|---|
| `--port /dev/cu.usbmodemXXXX` | All | Uses this serial port. Without this option, the script finds the port. To see the ports, run `ls /dev/cu.usbmodem*`. |
| `--verbose` | All | Shows more data in the output and in the log |
| `--tetherkit-bin PATH` | All, but not `cst_open_gate.py` | Uses the TetherKit program at this path |
| `--manual` | Apply and restore of the CFexpress mod | Does not start the USB network connection. You start TetherKit and `adb` yourself in another Terminal window. |
| `--replace-with-stock` | `restore_config_mod.py` | Replaces a `plugins.conf` that has unknown changes with the original DJI file. The script uses only a copy whose SHA-256 checksum is the checksum of the DJI file. The copy comes from the camera or from your Mac. Firmware 01.05.1802 only. |
| `--experimental` | `open_gate.py install` | Necessary. With this option, you agree that open gate is experimental. |
| `--without-playback` | `open_gate.py install` | Does not install the playback fix |
| `--without-af` | `open_gate.py install` | Does not install the autofocus fix |
| `--assume-6k-head` | `open_gate.py install` | Continues when the script cannot identify the head. It has no effect when the script identifies an X9-8K head. |
| `--perf-trace` | `collect_diagnostics.py` | Also copies the camera's two newest trace files. The script cannot remove serial numbers from them. Use it only when you are asked to. |

## License

The MIT License applies to the scripts in this project. See [LICENSE](LICENSE). The license does not apply to TetherKit, `adb` or pyserial. The scripts install these items, and each item has its own license.

ProRes is a trademark of Apple Inc. DJI, Ronin and PROSSD are trademarks of SZ DJI Technology Co., Ltd. This project has no connection with Apple or DJI.
