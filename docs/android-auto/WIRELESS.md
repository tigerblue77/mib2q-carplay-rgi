# Wireless Android Auto

Android Auto over Wi-Fi carries the same byte stream as over a cable. The stock receiver (`gal`) only accepts it from a USB phone, so the stack brings the stream to the head unit and presents it as one.

It is off by default, and a cable session never goes through any of it.

## 📱 The USB phone

`libaa_wireless.so` (`aa_wireless/usb_over_tcp.c`) stands in for the 19 `usbd_*` functions `gal` calls. It shows one phone in accessory mode (18D1:2D00) with a bulk IN and a bulk OUT endpoint, backed by a TCP connection to `127.0.0.1:19822`.

| Event | What `gal` sees |
| --- | --- |
| The connection opens | The phone is plugged in |
| Bytes arrive | A bulk IN transfer completes |
| The connection closes or fails | The phone is unplugged |
| Nobody listens for 10 s | No phone |

`aa_startup.sh` preloads the library only when `AA_WIRELESS_MODE=1` is in its environment. Without that variable each function calls the real one in `libusbdi.so.2`. `AA_WIRELESS_PORT` changes the port. The log is `/tmp/aa_wireless_usb.log`.

`smartphone_integrator`'s adapter sets `AA_WIRELESS_MODE`, and the wireless daemon listens on port 19822.

## 🧪 Tests

`scripts/test_aa_wireless.sh` drives the 19 functions over a local TCP connection, with address, undefined behaviour and thread sanitizers: plug, transfers both ways, timeout, abort, close from a callback, unplug.

## 🙏 Origin

From [kamgurgul/mib2q-carplay](https://github.com/kamgurgul/mib2q-carplay), GPL-3.0.
