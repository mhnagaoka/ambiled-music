# ambiled-music

Drive an SP616E addressable-LED controller from Linux over USB, reacting to whatever plays on the PC's default audio output.

## Hardware

- **SP616E**: 5 V USB + Bluetooth "music LED controller, compatible with AmbiBox", for WS2812B-type strips (pins VCC/DAT/GND, powered by USB or a 5 V DC jack).
- Shows up as a **CH340** serial port: USB ID `1a86:7523`, in-kernel `ch341` driver, `/dev/ttyUSB0`.
- Buttons: **S** cycles the built-in effects, **M** toggles built-in effects ↔ AmbiBox mode, **Power** on/off.

## Protocol

- The controller only accepts serial data in **AmbiBox mode**: press **M** first. The built-in animation stops, which looks like a pause.
- Protocol is **AmbiLED**, not Adalight (Adalight frames are ignored at every baud rate). **115200 baud**, 8N1.
- Frame: 3 bytes per LED, each 0–250, then one terminator byte `0xFF`. Never send values above 250: they collide with the terminator.
- Byte order is **GRB** (WS2812B). Sent as RGB, magenta shows as cyan.
- The controller sends nothing back (no handshake), and holds the last frame until told otherwise.
- 115200 baud carries about 11.5 kB/s. A 30-LED frame is 91 bytes, so stay at or under ~60 frames/s, or the line saturates and the strip goes dark.

## Setup

1. Serial port access: `/dev/ttyUSB0` is `root:uucp 0660` on Arch (`dialout` on Fedora-based systems).
   ```
   sudo usermod -aG uucp $USER
   ```
   Then **reboot**. Logging out may not be enough: with `Linger=yes`, `systemd --user` survives logout and keeps the old groups for everything it launches. For a single shell without rebooting: `sg uucp -c '<cmd>'`.
   On Fedora atomic systems (Bazzite, Silverblue) `dialout` lives in `/usr/lib/group`, so copy it to `/etc/group` before `usermod`:
   ```
   grep -E '^dialout:' /etc/group || grep -E '^dialout:' /usr/lib/group | sudo tee -a /etc/group
   sudo usermod -aG dialout $USER
   ```
2. [uv](https://docs.astral.sh/uv/) for `sp616e-music.py` (it pulls numpy through PEP 723 inline metadata).
3. Audio capture: `parec` (pulseaudio-utils) if on PATH, otherwise `pw-record` (ships with PipeWire).

Port (`/dev/ttyUSB0`), LED count (30) and byte order are constants at the top of `sp616e-music.py`.

## Usage

Press **M** on the controller, then:

```
uv run --script sp616e-music.py                        # no args = beat --bass
uv run --script sp616e-music.py pulse                  # looks change every 10 s
uv run --script sp616e-music.py pulse --interval 3
uv run --script sp616e-music.py pulse --color 0,120,250  # fixed color (R,G,B, 0-250)
uv run --script sp616e-music.py beat --bass 100 --threshold 0.9
uv run --script sp616e-music.py vu
uv run --script sp616e-music.py spectrum
```

Modes:

- **pulse**: whole strip follows the beat; 13 looks (solid, rainbows, comet, wave, sparkle, fire, …) rotate every `--interval` seconds, or a fixed `--color`.
- **beat**: one solid color, brightness follows the music; the hue jumps when the level crosses `--threshold` (0..1, default 0.8). `--bass [HZ]` (default 150) triggers only on low-frequency energy, e.g. kick drums. Put the mode before `--bass`.
- **vu**: bar graph green → yellow → red with a falling white peak dot.
- **spectrum**: one LED per log-spaced band from 50 Hz to 16 kHz, red (bass, LED 1) to violet (treble).

Tuning knobs (attack/release, dB range, peak fall, FFT sizes, …) are constants at the top of the file. `GAMMA` (2.4) darkens low values before sending: the LEDs are linear, so without it the strip looks washed out and slow to go dark. The web page has the same correction as a slider. Ctrl+C, `kill` or closing the terminal turns the strip off.

`sp616e-ambiled-test.py` is a stdlib-only sanity check: red, green, blue for 5 s each.

```
python3 sp616e-ambiled-test.py /dev/ttyUSB0 30 115200
```

It sends raw RGB bytes, so on a GRB strip red and green appear swapped.

## Web version

Live: **https://mhnagaoka.github.io/ambiled-music/** (GitHub Pages, updated on every push to `main`).

`index.html` runs all four modes in a Chromium browser (Chrome, Edge): Web Serial for the port, Web Audio for the capture. Press **M**, open the page, click **Conectar fita** and pick the CH340 port (asked only the first time), pick the mode, then **Capturar áudio**: choose the tab that is playing and keep "share audio" ticked. Only tabs carry audio: on Wayland, screen and window capture go through xdg-desktop-portal, which gives video only. Audio comes from `getDisplayMedia`: Chromium hides PipeWire monitor sources from `getUserMedia`, so that route would need a virtual source set up by hand. To run a local copy, serve it (Web Serial needs a secure context, so `file://` may fail): `python3 -m http.server` and open `http://localhost:8000/`.

Not WebUSB: the kernel's `ch341` driver owns the device, and Chrome on Linux won't detach it.

The page opens the port at 115201 baud, not 115200. Chromium builds compiled against glibc 2.42 or newer, such as the Flathub Chromium Flatpak (Bazzite), put the new numeric `B115200` constant straight into the termios bit field: output speed becomes 0, input speed 50, and the port stays at whatever speed it had before, so the strip ignores everything and frames crawl out at 9600. Symptom: `stty -F /dev/ttyUSB0 -a` shows `ispeed 50 baud; ospeed 0 baud` after the page used the port. A non-standard rate takes Chromium's other code path, and the CH340 rounds it to the same real speed. Upstream bug: https://issues.chromium.org/issues/456677057 (Fedora's and Arch's own `chromium` packages carry a fix; official Google Chrome is built against an old glibc and never had the problem).

## Known quirks

- When playback pauses, PipeWire suspends the sink and the capture stream delivers no data at all. The script treats 100 ms without data as silence, so the strip fades to dark instead of freezing on the last frame.
- Frame drops depend on the gap between frames, and not monotonically: in a one-LED sweep timed with `tcdrain`, 30 ms was clean while 40 ms and ~17 ms skipped LEDs in a regular pattern (likely beating against the controller's own refresh cycle); 10 ms turned the strip dark. The music modes (~54 frames/s) hide this because the next frame follows right away; the page's connect sweep uses 30 ms.
- On exit the black frame is sent three times, 50 ms apart. A single one was sometimes dropped by the controller and left the last frame lit; the root cause is unknown.
- When testing in the background, signal the `uv` PID itself: `cd dir && cmd &` makes `$!` a subshell, and killing it leaves the script orphaned and holding the port.
- HyperHDR and Hyperion.ng cannot drive this controller directly: their serial drivers speak Adalight, AWA and LightBerry APA102, not AmbiLED.
