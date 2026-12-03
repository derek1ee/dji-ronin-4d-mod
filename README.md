# DJI Ronin 4D: record ProRes to a CFexpress card

These scripts change one setting in the software of a DJI Ronin 4D camera. After the change, the camera records ProRes RAW, ProRes 4444 XQ and ProRes 422 HQ to a standard CFexpress Type B card. Without the change, the camera records ProRes RAW, ProRes 4444 XQ and the high ProRes 422 HQ modes only to a DJI PROSSD.

You run the scripts on a Mac. The Mac connects to the camera with a USB-C cable.

> [!WARNING]
> **Read this before you use the scripts.**
>
> - This project is not from DJI. DJI did not make, approve or endorse this project, and DJI does not support it.
> - This project is for educational purposes only.
> - You use the scripts at your own risk. The scripts change files in the camera software. A change to the camera software can make the camera stop working. It can also void your warranty.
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
- [Step 2: Apply the mod](#step-2-apply-the-mod)
- [Remove the mod](#remove-the-mod)
- [If a script fails](#if-a-script-fails)
- [Full rollback to stock](#full-rollback-to-stock)
- [Report a problem or a test result](#report-a-problem-or-a-test-result)
- [What the scripts change](#what-the-scripts-change)
- [Options](#options)
- [License](#license)

## What the scripts do

| Script | What it does |
|---|---|
| `scripts/apply_config_mod.py` | Applies the mod. It changes `security_verify_enable=1` to `security_verify_enable=0` in the camera file `/system/etc/plugins.conf`. |
| `scripts/restore_config_mod.py` | Removes the mod. It changes the value back to `1`, which gives the original DJI file again. |
| `scripts/prepare_camera.py --check-mac` | Checks your Mac. It does not need the camera. |

The apply script and the restore script do these steps:

1. They start a USB network connection and a debug connection to the camera. The debug connection stays until you power-cycle the camera.
2. They check the camera firmware and the file `plugins.conf`. They change the file only if it is exactly the DJI file or exactly the modded file. A SHA-256 checksum identifies each file. The only exception is the option `--replace-with-stock` (see [Options](#options)).
3. They copy the file to the camera's `/data` partition. The apply script also keeps a copy of the DJI file on your Mac.
4. They write the new file in one step. The camera never has a partly written file.
5. They restart the camera service and monitor it for 30 seconds. If the check fails after an apply, the script writes the original file back.
6. They set the system partition to read-only again.

The change stays when you power-cycle the camera. You do not run the script again after a restart.

## Supported cameras and computers

| Item | Supported | Tested |
|---|---|---|
| Camera | DJI Ronin 4D | X9-6K head. The X9-8K head is not tested. |
| Camera firmware | 01.05.1802 only | 01.05.1802 |
| Computer | Mac with macOS 13.3 or later | macOS 27.0 on Apple silicon. Intel Macs are not tested. |
| Python | Python 3 | Python 3.15 from Homebrew. With the Python 3.9 from Apple, the Mac check runs, but nobody tested it with a camera. |

The apply script stops on all other firmware versions. It does not change `plugins.conf` or the system partition. Windows and Linux are not supported.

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

## Step 2: Apply the mod

1. Start the camera. Wait until the live view shows.
2. Make sure that the camera does not record or play back a clip.
3. Quit DJI Assistant and DJI Studio. These apps can block the camera's serial port.
4. Connect the USB-C cable to the camera body and to your Mac.
5. Run this command:

   ```bash
   sudo $(which python3) scripts/apply_config_mod.py
   ```

   `sudo` asks for your Mac password. The script needs administrator rights for the USB network connection. `$(which python3)` makes `sudo` use the same Python 3 as the check in Step 1.

6. Read the result:
   - `REBOOT REQUIRED`: this occurs on the first run on a camera. The script wrote the VOFF marker, 4 bytes on the system partition. With this marker, the camera does not check the system partition when it starts, so the camera accepts the changed file. Power-cycle the camera, wait for the live view, and do step 5 again.
   - `MOD APPLIED`: the script installed the mod.
   - `Config already set to 0. Mod is active.`: the mod was already on the camera. The script changed nothing.
   - Any other result: see [If a script fails](#if-a-script-fails).

A run takes less than 2 minutes. During the run, the live view disappears for some seconds, because the script restarts the camera service. The apply script asks no questions if your Mac has all items from [Step 1](#step-1-check-your-mac). If an item is missing, the script asks `Install now? [y/N]`. If you answer no, the script stops with exit code `1`.

To test the mod, select ProRes RAW, record a short clip to the CFexpress card, and play it back. After the mod, the camera shows the CFexpress card as "PROSSD". This is normal.

## Remove the mod

Do steps 1 to 4 of [Step 2](#step-2-apply-the-mod). Then run this command:

```bash
sudo $(which python3) scripts/restore_config_mod.py
```

- `RESTORE COMPLETE`: the camera has the original DJI file again. ProRes RAW to CFexpress needs a PROSSD again.
- `Config already at stock value. Nothing to restore.`: the mod was not on the camera. The script changed nothing.
- `WARNING: the camera service did not pass the check on the stock file.`: the camera has the original DJI file again, but the camera service did not start correctly. Power-cycle the camera and make sure that the live view shows. Then [report the problem](#report-a-problem-or-a-test-result).

The restore does not remove the VOFF marker. To remove it, see [Full rollback to stock](#full-rollback-to-stock).

## If a script fails

> [!CAUTION]
> If the script shows `Do NOT power-cycle`, do not stop the camera. Keep the cable connected. Run the command that the script shows. Then [report the problem](#report-a-problem-or-a-test-result).

Each script gives an exit code when it stops. To see the exit code, run `echo $?` immediately after the script.

### Exit codes

| Exit code | Meaning | What to do |
|---|---|---|
| `0` | The script completed. This includes `REBOOT REQUIRED`. | If the result is `REBOOT REQUIRED`, power-cycle the camera and run the script again. |
| `1` | The script stopped before a change, or `plugins.conf` is the same as before the run. Read the line that starts with `ERROR`. | Use the table below. If the apply script says that the camera service did not pass the check, report the problem. |
| `3` | The script could not make sure that `plugins.conf` is correct. | Do not power-cycle the camera. Run `restore_config_mod.py`. Then report the problem. |

`prepare_camera.py` can also stop with exit code `10`. This means that it wrote the VOFF marker. Power-cycle the camera.

### Problems and solutions

| Message | Cause | What to do |
|---|---|---|
| `Could not open: …` | DJI Assistant, DJI Studio or another app uses the serial port. | Quit the app. Run the script again. |
| `Debug bridge activation failed` | The camera was not ready, or the script used the wrong serial port. | Wait 10 seconds after the camera starts. Run the script again. If you have more than one serial device, use `--port` (see [Options](#options)). |
| `No new feth interface appeared after 15s` | An old TetherKit process is still active. | Run `sudo pkill tetherkit-cli`. Run the script again. |
| `Could not connect ADB` | The camera did not accept the command connection. | Power-cycle the camera. Run the script again. If the problem continues, report it. |
| `SELinux is Enforcing` | The debug connection did not complete. | Power-cycle the camera. Run the script again. |
| `this camera runs firmware build …` | The camera has a different firmware version. | The mod is not available for this firmware. The script changed nothing. |
| `plugins.conf has changes this script does not know` | Somebody changed the file by hand or with an older script. | Run `restore_config_mod.py --replace-with-stock`. Then run the apply script again. |
| `the camera service did not pass the check` | The camera service did not start correctly with the changed file. | The apply script wrote the original file back (exit code `1`). Report the problem. |
| `Backup failed. Aborting` | The `/data` partition on the camera is full, or the connection stopped. | Run the script again. If the problem continues, report it. |

## Full rollback to stock

`restore_config_mod.py` writes the original DJI `plugins.conf` back. Some changes stay after the restore:

- **The VOFF marker.** No script removes it. To remove it, use DJI Assistant:
  1. Install a different firmware version.
  2. Install firmware 01.05.1802 again.

  This rewrites the system partition. A new installation of the same firmware version does not remove the marker.
- **Files in the camera's `/data` partition.** These are copies of `plugins.conf` (`/data/plugins.conf.bak`, `.bak.meta`, `.bak.stale` and `.found`) and the setting `persist.adb.tcp.port=5555`. They do not change how the camera operates. A firmware installation does not remove them.
- **Files on your Mac.** Remove these items:
  - `~/Library/Application Support/ronin4d-mod/`
  - `~/.local/bin/tetherkit-cli` and `~/.local/bin/tetherkit-cli.build-info`
  - the folder of this project, with its `logs/` folder

  You can also remove the Homebrew packages: `brew uninstall android-platform-tools cmake libusb`.

## Report a problem or a test result

Each run writes a log file to the folder `logs/` in this project. The script shows the log file name at the start and at the end of the run.

**Read the log before you send it.** The log contains:

- your Mac user name and the path of your home folder
- the paths of Python, `adb`, TetherKit and this project
- the serial port names
- the camera model and firmware build
- the output of the commands on the camera
- if the command connection failed: network data from your Mac, which includes the hardware (MAC) address of the camera's USB network connection

The log does not contain the serial number of the camera. The scripts do not read it. You can replace your user name in the log before you send it.

Send this data:

1. The log file of each run.
2. The camera head (X9-6K or X9-8K) and the firmware version.
3. The macOS version and the Mac model.
4. The commands that you ran, and the exit code of each run.
5. What the camera showed. For a test result, include the format, resolution and frame rate that you recorded.

To send the data, open an issue on the GitHub page of this project.

## What the scripts change

### On the camera

| Change | How long it stays |
|---|---|
| One line in `/system/etc/plugins.conf` | Until you run the restore script |
| The VOFF marker on the system partition (4 bytes) | Until a firmware installation that changes the version |
| Copies of `plugins.conf` in `/data` | No script removes them. A firmware installation does not remove them. |
| The setting `persist.adb.tcp.port=5555` in `/data`. It has no effect. | No script removes it. A firmware installation does not remove it. |
| SELinux in permissive mode, and an `adb` command connection with root access over the USB network | Until you power-cycle the camera |

### On your Mac

| Change | Where |
|---|---|
| Log files | `logs/` in this project |
| A copy of the DJI `plugins.conf` | `~/Library/Application Support/ronin4d-mod/backups/` |
| pyserial | `~/Library/Application Support/ronin4d-mod/pydeps/` |
| TetherKit | `~/.local/bin/tetherkit-cli` and `~/.local/bin/tetherkit-cli.build-info` |
| `adb`, `cmake` and `libusb`, if the scripts installed them | Homebrew |
| A network interface for the camera (`feth`, address `192.168.42.1`) | Only while a script runs |

The copies on your Mac are only for you. Do not publish them.

## Options

| Option | Scripts | What it does |
|---|---|---|
| `--port /dev/cu.usbmodemXXXX` | Apply, restore, prepare | Uses this serial port. Without this option, the script finds the port. To see the ports, run `ls /dev/cu.usbmodem*`. |
| `--verbose` | Apply, restore, prepare | Shows more data in the output and in the log |
| `--tetherkit-bin PATH` | Apply, restore, prepare | Uses the TetherKit program at this path |
| `--manual` | Apply, restore | Does not start the USB network connection. You start TetherKit and `adb` yourself in another Terminal window. |
| `--replace-with-stock` | Restore | Replaces a `plugins.conf` that has unknown changes with the original DJI file. The script uses only a copy whose SHA-256 checksum is the checksum of the DJI file. The copy comes from the camera or from your Mac. Firmware 01.05.1802 only. |

## License

The MIT License applies to the scripts in this project. See [LICENSE](LICENSE). The license does not apply to TetherKit, `adb` or pyserial. The scripts install these items, and each item has its own license.

ProRes is a trademark of Apple Inc. DJI, Ronin and PROSSD are trademarks of SZ DJI Technology Co., Ltd. This project has no connection with Apple or DJI.
