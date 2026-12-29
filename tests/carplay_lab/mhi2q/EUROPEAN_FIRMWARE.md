# Test an installer on European firmware

This page takes you from your own firmware files to a result you can post. The lab boots the unit's app, HMI and system partitions in an emulator, then runs the release's own install, update, uninstall and rescue scripts on them. Nothing touches a car.

No European firmware has been run here yet. The first run may well stop early, and where it stops is a useful result too: see [Send the result back](#send-the-result-back).

The firmware is proprietary. Keep it on your machine, use your own copy, and never attach any of it to an issue or a pull request.

## Files to supply

| File | What it is | Where to put it |
| --- | --- | --- |
| `app.img`, `hmi.img`, `system.img` | Raw QNX6 volumes of an MU1329 unit, described below | One folder, `$IMAGES` |
| Three libraries and `lsd.jxe` | Extracted from the same firmware, listed below | One folder, `$EXTRACTED`, with the paths below |
| `mhi2q-qemu.zip` | The October 22 BSP, SHA-256 `662834d113a4089d9394c616c4817b2bb81278c3ce84578ef6adbb18f50cac97` | Anywhere, `$BSP` |
| An unzipped M.I.B. card | Its `apps/` folder must contain `apps/sbin/beta/micropython`, which the installer uses | Any folder, `$MIB` |
| `install_*.zip` and `uninstall_*.zip` | The packages to test, from `scripts/prepare_install.sh` or a release | Anywhere |

The volumes, as the lab checks them:

| Image | Must contain at its root | Largest size |
| --- | --- | --- |
| `app.img` | `/eso/hmi/lsd/jars` and `/eso/bin/apps/dio_manager` (mounted on `/mnt/app`) | 1 GiB |
| `hmi.img` | `/lsd.jxe` and `/jre/bin/j9` (mounted on `/ifs`) | 256 MiB |
| `system.img` | `/etc/eso/production` (mounted on `/mnt/system`) | 16 MiB |

`$EXTRACTED` needs only these files:

```
ifs2/ifs_coreservices3/lib/libasound.so.2
ifs2/ifs_coreservices3/lib/libbacktrace.so.1
ifs2/ifs_display/proc/boot/libcommonUtils.so
ifs2/ifs_hmi/ifs/lsd.jxe
```

### Make them from an update package

If you own the update package of the unit's firmware, `lab.sh split` makes both folders. Unpack the package first, for example with 7-Zip, so that it holds an `MMX2QC` directory:

```sh
$lab split --profile $PROFILE --package /path/to/unpacked-package --out /path/to/split
IMAGES=/path/to/split/images
EXTRACTED=/path/to/split/firmware
```

`$lab` and `$PROFILE` are set under [Run it](#run-it). The tool only reads the package and downloads nothing. It recognizes the parts by their content and stops if one is missing or found twice. It also stops if the package names another train, or if `lsd.jxe` has the wrong size.

- `app.img` and `system.img` are copies of the volumes in `MMX2QC/app` and `MMX2QC/efs-sys`.
- `hmi.img` is rebuilt from the `ifs_hmi` image in `MMX2QC/mifs-stage2`, with `mkqnx6fsimg` from the toolchain image. It is then read back and compared with its source. Because it is rebuilt, its hash cannot be compared with someone else's.

It has only been tested on small generated files, never on a real package. If you have the MU1316 package and its `hmi.img`, check the tool on them first. For that train it compares every other file with the hashes in the repository:

```sh
$lab split --profile mu1316 --package /path/to/mu1316-package --out /tmp/mu1316-split --compare-hmi /path/to/mu1316/hmi.img
```

Two cases stop it on purpose: a stage 2 image compressed as LZOZ, and programs that `mkifs` changed to run in place. If you meet one, extract `ifs2.img` with QNX's `dumpifs` and tell us which.

## Prepare the machine

You need Python 3.12 or newer, Docker, a JDK 8 and the `qnx65-armv7-toolchain:latest` image ([how to build it](../../../docs/build-and-deploy/BUILD_SYSTEM.md#-the-toolchain)).

On macOS, with the Xcode command-line tools:

```sh
brew install python@3.12 ninja pkg-config glib pixman dtc libslirp ffmpeg
```

On Ubuntu 24.04:

```sh
sudo apt install build-essential python3-venv ninja-build pkg-config curl xz-utils patch \
  libglib2.0-dev libpixman-1-dev libfdt-dev libslirp-dev libgl-dev libegl-dev \
  libavcodec-dev libavutil-dev libswscale-dev
```

Every run keeps several copies of a disk as large as the three images together. Allow for about ten.

## Run it

From the root of the repository. Use `mu1329-p5152` instead for `MHI2Q_ER_AUG22_P5152`.

```sh
PROFILE=mu1329-p5092             # MHI2Q_ER_AUG22_P5092
IMAGES=/path/to/images
EXTRACTED=/path/to/extracted
BSP=/path/to/mhi2q-qemu.zip
MIB=/path/to/unzipped-mib-card
JDK8=/path/to/jdk8
INSTALL=/path/to/install.zip
UNINSTALL=/path/to/uninstall.zip
RESULTS=build/european-results   # a new folder for each complete run
lab=tests/carplay_lab/mhi2q/lab.sh
```

Once per machine and firmware:

```sh
$lab build
$lab pin --profile $PROFILE --images "$IMAGES" --firmware "$EXTRACTED"
$lab prepare --profile $PROFILE --bsp "$BSP" --images "$IMAGES" --firmware "$EXTRACTED" --jdk "$JDK8"
$lab disk-prepare --profile $PROFILE --bsp "$BSP"
```

Then check that the stock menu appears before anything else. This takes one boot, with the partitions in memory:

```sh
$lab menu --profile $PROFILE --installer "$INSTALL"
```

And the tests themselves:

```sh
$lab install-e2e --profile $PROFILE --installer "$INSTALL" --uninstaller "$UNINSTALL" --mib "$MIB" --out "$RESULTS"
$lab rescue-e2e --profile $PROFILE --installer "$INSTALL" --uninstaller "$UNINSTALL" --mib "$MIB" --out "$RESULTS"
$lab power-cuts --profile $PROFILE --installer "$INSTALL" --uninstaller "$UNINSTALL" --mib "$MIB" --out "$RESULTS"
```

| Command | Covers | Boots |
| --- | --- | --- |
| `install-e2e` | Install, update, uninstall, and the menu after each. Add `--previous old_install.zip` to update from an older release. | 7 |
| `rescue-e2e` | The rescue card on a damaged install and on three interrupted ones | 21 |
| `power-cuts` | Power cuts during install, update and uninstall | 66 |

A boot is stopped after 15 minutes; `--timeout` changes that. For a short first pass of `power-cuts`, add `--phase install --kills 1 --replays 50 --boots 1`.

If you also have the MU1316 files, run `disk-prepare` and `install-e2e` with `--profile mu1316` first. When that fails too, the lab is at fault and not the European firmware.

## If it stops early

Each run has a folder in `$RESULTS`, with one subfolder per boot. `serial.log` there is what the guest printed. `result.json` has `reached`, the list of stages the last boot got through.

| `reached` in `result.json` | Look at |
| --- | --- |
| No `disk step done` | The boot stopped before the disk was set up. |
| No `app mounted`, `system mounted` or `persist mounted` | The guest did not find the USB disk (all three are missing), or its QNX6 driver refused that volume. |
| `script finished`, but no `app writable` or `system writable` | The driver refused to remount the volume read-write. The disk is mounted with `sync=optional` to avoid the usual cause, but this has never been tried on a USB disk. Try `sync=none` in `DISK_MOUNT`, in [disk_guest.py](disk_guest.py), then move the `<profile>-disk` kit away and run `disk-prepare` again. With `sync=none` the driver never flushes, so do not trust `power-cuts` then. |
| `script finished`, but no `RAM disk writable` | `/ramdisk` is missing, and the installer cannot take its lock. Look for `devb-ram` in `serial.log`. |
| `app writable` and `system writable` | The volumes are fine and the installer itself failed. Its messages are in `serial.log`. |

The two `writable` stages are only tested, and only listed, after a script has failed.

## Send the result back

Logs, screenshots, disk images and the raw `result.json` can contain or quote firmware. Do not post them. This writes a filtered copy, and works for failed runs too:

```sh
$lab publish --commit "$(git rev-parse HEAD)" --out public.json "$RESULTS"/*/result.json
```

Please post:

1. `public.json`. It has the train, the mode, pass or fail, the stages reached, counts and hashes. [publish.py](publish.py) lists every field it lets through.
2. `~/.local/share/mhi2-carplay/pins/<profile>.json`. It has SHA-256 hashes and one file size. With it, the train can be pinned for everyone. If you used `lab.sh split`, post its `sources.json` too: it has the hash of `ifs2.img`, which does not depend on who made `hmi.img`.
3. The commit, if you changed anything in the lab, and what you changed.
4. The name of the last command that worked. If a command failed before it made a `result.json`, say which one and describe the error in your own words, without file contents or paths from the firmware.
