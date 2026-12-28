# Android Auto

The stock Android Auto receiver (`gal` with `libautoreceiver.so`) stays in charge of the centre screen. `libaa_cluster_hook.so` adds a second display to it, so the phone can send its map to the Virtual Cockpit.

The hook is started by `aa_startup.sh` (see [Start](#-start)). The installer adds both only when asked ([Android Auto (optional)](../build-and-deploy/DEPLOY_AND_RELEASE.md#android-auto-optional)). It has run on host tests only in this repository; the code it comes from is used in cars (see [Firmware porting](FIRMWARE_PORTING.md)).

## 🗺️ What the hook does

| File | Role |
| --- | --- |
| `aa_hook/aa_hook.c` | Registers a second video sink and an input endpoint for display 1, checks the receiver, forwards everything else |
| `aa_hook/aa_tee.c` | Sends the pictures to `altscreen_render` |
| `aa_hook/aa_focus.c` | Asks the phone for a key frame when the renderer needs one |
| `aa_hook/aa_yield.c` | Lets go of the renderer before `gal` starts or stops its own hardware decoder |
| `aa_hook/aa_uiconfig.c` | Tells the phone the safe area of the cockpit view |
| `aa_hook/aa_navxlate.c` | Translates newer turn messages into the pair the 2016 receiver knows, and writes the lanes to `/tmp/aa_lanes` |

The phone encodes 1920x1080 with margins and draws in the centred 1440x540 area. `altscreen_render` shows that area only (`altscreen_render/alt_viewport.h`).

The hook is a client of the renderer's video port, `127.0.0.1:19831`, with the same framing as the CarPlay hook (`common/alt_video_wire.h`). It connects only while a cluster stream runs. The renderer serves one client at a time, so a CarPlay session and an Android Auto session must not overlap.

`altscreen_render` writes its pid to `/tmp/altscreen_render.hw_active` while it holds a hardware decoder. `aa_yield.c` waits for that file to go away, for 1.5 s at most.

## 🚀 Start

`deploy/smartphone_integrator/aa_startup.sh` takes the place of `gal` in the `children.gal` entry of `smartphone_integrator.json`. It becomes `gal` with `exec`, so the integrator still watches the process it started.

| State of the unit | What starts |
| --- | --- |
| No `/mnt/app/root/android_auto.on` | Stock `gal`, nothing else |
| `android_auto.on` | `carplay_monitor.sh` for the two renderers, then `gal` with the hook |
| `android_auto.on` and `aa_cluster.off` | `carplay_monitor.sh`, then `gal` without the hook |
| Hook or monitor not installed | `gal` without the missing part |
| The last `gal` died while loading the hook | `gal` without the hook, until the next reboot |
| A session over Wi-Fi | Same as above, with one more library ([Wireless Android Auto](WIRELESS.md)) |

For the last case the wrapper creates `/tmp/aa_hook.pending` before it starts `gal`, and the hook removes it once it is loaded. If `gal` is stopped before that point for another reason, the unit also stays on stock until the next reboot.

The wrapper must exist before the integrator refers to it: `smartphone_integrator` cannot start Android Auto if `exec` names a missing file. The installer keeps that order. By hand:

1. Copy `aa_startup.sh`, `carplay_monitor.sh`, `carplay_processes.sh`, `carplay.env` and `libaa_cluster_hook.so` to `/mnt/app/root/hooks`, and make the first two executable.
2. In `/mnt/system/etc/eso/production/smartphone_integrator.json`, compare the `gal` child with `deploy/smartphone_integrator/aa_child_stock.json`. If they are the same, replace it with `aa_child.json`. If not, keep a copy and change `exec` and `path` only.
3. Create `/mnt/app/root/android_auto.on` and reboot.

To go back, remove `android_auto.on`. Before the hooks directory is removed, put the original `gal` child back in the integrator's file.

## 🛟 Staying on stock Android Auto

The library only forwards calls unless all of these hold:

- `AA_CLUSTER_HOOK=1` is in the environment of `gal`;
- `/mnt/app/root/aa_cluster.off` does not exist;
- the receiver matches a known profile ([Firmware porting](FIRMWARE_PORTING.md)).

If `gal` is a build without a profile and dies before the first cluster picture, the next start stays on stock until the next reboot.

Single features can be turned off with a file in `/mnt/app/root/`:

| File | Effect |
| --- | --- |
| `aa_cluster.off` | No cluster display |
| `aa_cluster.navxlate_off` | Newer turn messages are left alone |
| `aa_cluster.relayout_off` | The safe area is sent at connect only |
| `aa_cluster.keyframe_refocus_off` | The hook never asks for a key frame |
| `aa_cluster.turncard_off` | The phone keeps its own turn card |
| `aa_cluster.dpi`, `aa_cluster.insets` | Density (80 to 400) and safe areas (12 numbers) |

The log is `/tmp/aa_cluster_hook.log`.

## 🔧 Build and test

```sh
./scripts/build_aa_hook.sh      # build/libaa_cluster_hook.so and build/libaa_wireless.so
sh scripts/test_aa_hook.sh      # host tests
sh scripts/test_aa_startup.sh   # the wrapper, under each shell found
sh scripts/test_aa_wireless.sh  # the wireless USB phone
```

The build fails if a library exports anything other than the functions in its `.exports.map`.

## 🙏 Origin

The hook comes from [wasimlhr/mib2q-android-auto-cluster](https://github.com/wasimlhr/mib2q-android-auto-cluster) and [kamgurgul/mib2q-carplay](https://github.com/kamgurgul/mib2q-carplay), after the video sink injection of OneB1t and chopinwong01 (mhi2-android-auto-video-vc). All GPL-3.0.
