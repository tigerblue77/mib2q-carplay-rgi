# Android Auto

The stock Android Auto receiver (`gal` with `libautoreceiver.so`) stays in charge of the centre screen. `libaa_cluster_hook.so` adds a second display to it, so the phone can send its map to the Virtual Cockpit.

The hook is not installed or started by any package yet. It has run on host tests only in this repository; the code it comes from is used in cars (see [Firmware porting](FIRMWARE_PORTING.md)).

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
./scripts/build_aa_hook.sh      # build/libaa_cluster_hook.so
sh scripts/test_aa_hook.sh      # host tests
```

The build fails if the library exports anything other than the functions in `aa_hook/aa_hook.exports.map`.

## 🙏 Origin

The hook comes from [wasimlhr/mib2q-android-auto-cluster](https://github.com/wasimlhr/mib2q-android-auto-cluster) and [kamgurgul/mib2q-carplay](https://github.com/kamgurgul/mib2q-carplay), after the video sink injection of OneB1t and chopinwong01 (mhi2-android-auto-video-vc). All GPL-3.0.
