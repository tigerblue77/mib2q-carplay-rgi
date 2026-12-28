# Receiver profile for a firmware

The cluster hook writes into objects of the stock `libautoreceiver.so`, so it runs only on a receiver it has a profile for: `profiles[]` in `aa_hook/aa_hook.c`, the symbol offsets of that exact build. On any other receiver Android Auto stays stock and `/tmp/aa_cluster_hook.log` gets an `abi.fingerprint` line.

A profile also holds two addresses of the `gal` build it was checked with. A known receiver under another `gal` runs `unpinned`: the marker `/tmp/aa_cluster.unpinned` exists from start-up until the first cluster picture or a normal exit. If `gal` dies in between, the next start finds the marker and stays on stock until the next reboot. At worst one session is lost.

## Known receivers

All of them carry the same `libautoreceiver.so` (sha256 `6ef4abea…`). The car results are those reported to wasimlhr and kamgurgul for their versions of the hook. They have not been repeated with this one.

| Firmware | Profile | Reported on a car |
| --- | --- | --- |
| `MHI2Q_US_AUG22_P3639` MU0918 | `MU0918` | yes, by wasimlhr |
| `MHI2Q_ER_AUG22_P5152` MU1329 | `P5152` | yes, Audi A5 F5 |
| `MHI2Q_US_AUG22_P5087` MU1316 | `P5152` (same two addresses) | yes, kamgurgul issues 34, 41, 43 |
| `MHI2Q_KR_AUG22_P1201` MU1201 | `P1201` | no |
| `MHI2Q_JP_AUG22_P1017` MU1017 | `MU1017` | yes, Audi S4 B9, kamgurgul issue 74 |

## Another firmware

Copy `gal` and `libautoreceiver.so` from your own unit. They are stock files: never commit or share them.

```sh
python3 scripts/aa_receiver_profile.py gal libautoreceiver.so
```

The script says whether a profile already applies, or prints a candidate entry. Its offsets must equal the `abi.fingerprint` line of the unit.

The offsets prove the symbol layout only. Before trusting a new entry, check these object layouts in the disassembly of the new receiver:

| Object | Offsets the hook uses |
| --- | --- |
| `ProtocolEndpointBase` | +0 vtable, +4 open flag, +5 channel, +8 router, +12 service id |
| `VideoSink` | size 0x50, +0x14, +0x18 session, +0x1c, +0x30, +0x40/+0x44 configurations, +0x4c; vtable slots 0-2 and 7-14 |
| `VideoConfiguration` | +0x08/+0x18/+0x1c unknown-fields string, +0x28 codec resolution |
| `ServiceDiscoveryResponse` and service | +0x28/+0x2c services, +0x58 id, +0x2c media (+0x40/+0x44 configurations), +0x20/+0x30 input |
| `MessageRouter` | endpoint table at (id+64)*4 |
| `shared_ptr<IoBuffer>`, `IoBuffer` | +4; base +0, offset +8, end +12 |
| `ChannelOpenRequest`, `VideoFocusRequest` | +0x2c |

`/mnt/app/root/aa_cluster.abi_trial` runs the hook on a receiver without a profile when every symbol resolves and the load-time checks pass. If a layout differs, `gal` can crash and Android Auto restarts. Use it only for a supervised test; remove it to return to stock.
