# a1-evo-avr-shim

A small TCP shim that fixes `GET_AVRSTS` timeouts between
[A1 Evo Express](https://www.avsforum.com/threads/a1-evo-express-from-oca-the-latest-version-hes-conjured-up.3331417/)
(by OCA) and Denon / Marantz AV receivers.

If A1 Evo Express connects to your receiver and then hangs like this:

```
Establishing connection to AVR...
√ Connection successful.
[GET_AVRSTS] Timed out waiting for Config JSON response (no data received for 20000ms).
Failed to get necessary AVR status/info: [GET_AVRSTS] Timed out waiting for Config JSON response
 -> AVR status fetch failed (Attempt 1/3). This can happen if the AVR is busy.
```

or, at the measurement pre-check stage:

```
 -> Reset AVR state...
 -> AVR state reset. Waiting for it to settle...
[GET_AVRSTS] Timed out waiting for PreCheck JSON response (no data received for 15000ms).
 -> Pre-measurement check failed (Attempt 1/3). AVR may be busy.
```

...then your receiver is almost certainly fine. This is a parsing bug, and this
shim works around it without touching the app or your receiver's settings.

## The bug

Responses on the AVR calibration port (TCP 1256) are framed like this:

```
'R' | total_len(2) | 00 00 | command(10) | flag(1) | payload_len(2) | payload | checksum(1)
```

where `checksum = sum(all preceding bytes) & 0xFF`.

A real `GET_AVRSTS` response captured from a Denon AVR-X3800H:

```
52 018e 0000 47 45 54 5f 41 56 52 53 54 53 00 017b 7b 22 48 50 50 6c 75 67 ...
 R  398        G  E  T  _  A  V  R  S  T  S     379  {  "  H  P  P  l  u  g
                                                 ^^^  ^^
                                     payload_len ─┘   └─ actual start of JSON
```

The payload is **379 bytes**, and `379 = 0x017B`. The low byte of that length
is `0x7B` — which is the ASCII character `{`.

A1 Evo Express scans the received buffer **as text** for the first `{` to locate
the start of the JSON. It therefore latches onto the *length byte* one position
too early and tries to parse:

```json
{{"HPPlug":false,"Mic":true,"AmpAssign":"2chBiAmp", ... }}
```

That is invalid JSON. The app treats it as an incomplete response and keeps
waiting for a remainder that already arrived in full, until its timeout fires.
The reported error is "no data received", which is misleading — all the data
arrived, in about 90 ms.

Whether you hit this is luck: it depends on the exact byte length of your
receiver's status JSON. This explains the folklore fixes:

| Reported "fix" | What actually happens |
|---|---|
| Unplug the calibration mic | `"Mic":false` is one byte longer than `"Mic":true` → payload becomes 380 (`0x017C` = `\|`) → no collision. But the app needs the mic plugged in to measure, so you get stuck at the next step. |
| Factory reset the receiver | Resets your speaker config, which changes the JSON's length, which moves you off the colliding length. |
| "It broke again after I changed something" | Any config change can land you back on a colliding length. Saving to Speaker Preset 2 is a frequently reported trigger. |

Colliding payload lengths are any where `payload_len & 0xFF == 0x7B`:
123, 379, 635, 891, ...

## The fix

The shim forwards ports 23, 80 and 1256 to your receiver. On port 1256 it
reassembles complete frames, and when a response's `payload_len` low byte would
collide with `{`, it appends a single space to the payload and fixes up both
length fields and the checksum:

```
payload 379 -> 380 (0x017C, low byte 0x7C '|'), checksum recomputed
```

The JSON itself is untouched and still parses. The first `{` in the buffer is
now the real start of the payload. Everything else, on every port, is forwarded
byte for byte.

## Requirements

- Python 3.7+
- The machine running A1 Evo Express must be able to reach the receiver

## Usage

Start the shim, pointing it at your receiver's real IP:

```
python avrshim.py 192.168.1.50
```

Or omit the address and let it find the receiver itself:

```
python avrshim.py
```

To just see what it finds without starting the shim:

```
python avrshim.py --list
```

On Windows you can double-click `run-avrshim.bat` instead, which prompts for the
IP and searches automatically if you leave it blank. Leave the window open.

### How the search works

It mirrors A1 Evo Express's own discovery so that "found" means the same thing
to both: an SSDP `M-SEARCH` to `239.255.255.250:1900` with `MX: 2` for the
targets `urn:schemas-denon-com:device:Receiver:1`,
`urn:schemas-upnp-org:device:MediaRenderer:1`, `upnp:rootdevice` and
`ssdp:all`; then each `LOCATION` header is fetched, and devices are kept when
their description matches `(Denon|Marantz)`.

It differs from the app in one deliberate way: the search is sent from **every**
local interface, not just the default one. On a machine with a VPN, VirtualBox
or WSL installed, a search sent from the wrong interface silently finds nothing
— which is a common reason the app reports `Found 0 distinct device
description(s)` on a network where the receiver is perfectly reachable.

If the search comes up empty, or finds more than one receiver, it tells you and
you pass the address explicitly. Discovery failing does not mean the shim will
not work; it only affects finding the address for you.

Then run A1 Evo Express as usual, and when it asks for the receiver's IP address,
give it:

```
127.0.0.1
```

**not** the receiver's real IP — that would bypass the shim.

Note that A1 Evo Express often fails to find receivers over UPnP/SSDP and falls
back to asking for the IP manually; that is normal and unrelated to this bug.

### Model name

On newer Denon firmware the legacy `/goform/` endpoint on port 80 is fronted by
nginx, which redirects to HTTPS and then returns 403:

```
Failed to get http://<ip>/goform/formMainZone_MainZoneXml.xml. Status: 301 Moved Permanently!
Could not get a valid model name from /goform/ endpoint.
```

This is harmless — just type your model when prompted (for example `X3800H`).
The legacy XML API still answers on port **8080** on these units
(`http://<ip>:8080/goform/Deviceinfo.xml`), which is where the model name lives
if you want to confirm it.

## Verifying it works

With the shim running:

```
python selftest.py 127.0.0.1
```

It sends `GET_AVRSTS` and `GET_AVRINF` through the shim and checks that the
first `{` lands at offset 18, that the frame's checksum is valid, and that the
JSON parses.

## Scope and limitations

- Verified against a Denon AVR-X3800H: the status/config fetch (`GET_AVRINF`,
  `GET_AVRSTS`) and telnet control now parse correctly through the shim.
- A full calibration run — `SET_SETDAT` / `SET_COEFDT` / `FINZ_COEFS` filter
  upload — has **not** been verified end to end. The shim only rewrites frames
  whose length byte collides with `{` and passes everything else through
  untouched, so it should be transparent to those stages, but that is reasoning
  rather than a tested claim.
- This does not patch A1 Evo Express. The parsing happens in compiled V8
  bytecode inside the packaged executable; the shim fixes the data on the wire
  instead.

## AI disclosure

This project was built with AI assistance. The protocol analysis, the diagnosis
of the `0x7B` length-byte collision, and the code in this repository were
produced by Anthropic's Claude (via Claude Code) working with the repository
owner. Commits are co-authored accordingly.

The findings are not speculation — they were verified against real hardware
(a Denon AVR-X3800H) by capturing live frames on port 1256: the 379-byte
payload, the resulting misplaced `{` at offset 17, and the checksum formula
were all confirmed on the wire, and `selftest.py` reproduces both the failure
(directly against the receiver) and the fix (through the shim). The limitations
in the section above are stated because they are genuinely untested, not as
boilerplate hedging.

## Credits

A1 Evo Express is by OCA (Obsessive Compulsive Audiophile). This repository is
an independent workaround, not affiliated with or endorsed by the author.
