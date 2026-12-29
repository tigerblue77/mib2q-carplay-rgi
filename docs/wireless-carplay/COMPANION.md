# CarPlay companion and phone access

_What the CarPlay menu cannot do from the HMI's Java, and the page for the phone. Tested on a PC only, not on a unit yet._

---

[Wireless overview](README.md) · [Source](../../wireless/companion/) · [Collecting logs](../build-and-deploy/DEPLOY_AND_RELEASE.md)

## 📋 What it is

`carplay-companion` is a small Rust program. Its only dependencies check a signed update (Ed25519 and SHA-256, vendored in the crate). `rc.local` starts it with the wireless stack, and starts it again if it ends. It connects to the menu (`CompanionServer.java`, `127.0.0.1:19812`) and waits. Units without the wireless stack have neither the program nor its rows.

| From the menu | To the menu | Row |
|---|---|---|
| `report` | `report=busy`, `saved`, `no_card`, `failed` | Save a bug report |
| `open`, `close` | `page=open ADDRESS CODE`, `closed`, `no_hotspot`, `failed` | Phone access |
| `row=...` for each row, `rows=end` | `settings`, `set ID VALUE` | The settings on the page |

## 🔐 Phone access

The driver presses "Phone access" on the MMI. The row then shows an address and a code of six digits. A phone on the car's Wi-Fi opens the address, enters the code, and can change the CarPlay settings, create a bug report and download it, and send an update. Nothing listens before that.

| Risk | What limits it |
|---|---|
| Someone else on the hotspot | A new code at each opening, five tries, then the page closes. |
| Page left open | It closes ten minutes after the last use, when the driver presses the row again, and when the HMI restarts. |
| Access from the mobile network | It listens on the hotspot's own address (`CP_IP_ADDRESS`), and PF lets port 8080 in from `uap0` only. |
| Another website in the phone's browser | Each request needs the exact `Host` and an `X-Session` header, which a browser does not let another site send. |
| A request that asks for more than planned | `Web::answer` lists every request. None carries a file name, a path or a command. |
| Personal data | The report is the public part only, cleaned by the same script. Crash dumps stay on the unit. |

It is plain HTTP: a certificate for a local address would only give a warning on the phone. Someone who knows the Wi-Fi password and records the traffic could read the code and the report. The page shows no password and no key.

## ⚙️ Settings on the phone

The page has no list of settings. `PhoneSettings.java` reads the rows of the menu on the MMI, with their labels, hints, choices and values, and the page draws them in the car's language. A row added to `CarPlaySettingsUi` is on the page too.

A change goes through `ChoiceModel.itemSelected`, like a press on the MMI, on the HMI's own thread. The menu stays the only one that stores and applies a setting. It refuses an unknown row, a value that is not one of the choices, and a row that is greyed out. It answers with all the rows, so the page always shows what the car has.

Wireless CarPlay, wired CarPlay and internet over Wi-Fi stay on the MMI only (`MMI_ONLY`): they could cut the phone off from the page. The rows exist once CarPlay settings have been opened on the MMI, which the driver does to open the page.

## 📥 The report for the phone

`carplay_report.sh phone` needs no SD card. It writes the cleaned files to `/mnt/ota/system/carplay_report`, beside the unit's own core dumps, and lists them. The companion puts them in a zip file in memory and deletes them. What a power cut leaves there is deleted by the next run.

## ⬆️ An update from the phone

The phone downloads `install_*.zip` with its mobile data and the page sends it to the car. The car prepares the M.I.B. card, and the driver starts the installer from the M.I.B. menu as usual. Nothing is installed from the page, and the car itself downloads nothing.

1. The page opens the zip and sends `manifest.sha256`, its signature and `build_info.txt`.
2. The car checks the signature against the keys of [`allowed_signers`](../../deploy/release/allowed_signers), which are built into the companion ([signed releases](../build-and-deploy/DEPLOY_AND_RELEASE.md#signed-releases)). It refuses a version built before the installed one: an old release stays signed, with its old defects.
3. The page sends each file by its line in the manifest. The car writes it in `mod.new` on the card and compares its SHA-256.
4. Once all the files are there, `mod` becomes `mod.old` and `mod.new` becomes `mod`. An own MFi identity in `mod/mfi` is copied. Older packages of this project are deleted, and any other script that was in `mod` is kept.

| If | Then |
|---|---|
| The transfer or the power is cut | `mod` is still the previous package. The next transfer starts again in an empty `mod.new`. |
| The power is cut between the two renames | The card has no `mod`, so M.I.B. has nothing to run. Send the update again. |
| A file on the card is damaged later | The installer checks every file against the manifest before it changes anything. |
| The release is signed with a key that the installed version does not know | It is refused. Copy it to the card with a computer once. |

The card is the first of `/fs/sda0` and `/fs/sdb0` that holds `apps` and `esd`, the folders of M.I.B., and not `navDatabase`. The section is not on the page while `allowed_signers` has no key, or when the browser cannot open a zip (before iOS 16.4). A home-made build still goes on the card with a computer.

## ✅ Checks

```sh
cargo test --manifest-path wireless/companion/Cargo.toml
bash scripts/test_java_transports.sh
sh scripts/test_logging_mib.sh
python3 tests/upmix_lang_test.py
```

To verify on a unit: whether port 8080 is free, whether the page opens while the phone uses wireless CarPlay, and the playback while a report is made. For an update: whether the phone keeps its mobile data on the car's Wi-Fi, the time a whole package takes, a rename of a folder on the FAT card, and a card taken out during the transfer.
