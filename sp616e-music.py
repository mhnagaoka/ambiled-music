#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy"]
# ///
# Drive the SP616E strip with the PC's audio (whatever plays on the default output).
# Controller must be in AmbiBox mode (button M). Protocol: AmbiLED, 115200 baud.
# usage: uv run --script sp616e-music.py [pulse|beat|vu|spectrum] [options]   (no args = beat --bass)
#   pulse:    whole strip brightness follows the beat; colors/effects rotate every
#             --interval seconds (default 10), or a fixed color with --color
#   beat:     one solid color, brightness follows the music; the color jumps when the
#             level crosses --threshold (0..1, default 0.8), e.g. on drum hits;
#             --bass [HZ] makes only the lows (default < 150 Hz) trigger the change
#   vu:       bar graph green -> yellow -> red with a falling peak dot
#   spectrum: one LED per frequency band, bass (red) at LED 1 to treble (violet)
import argparse, colorsys, math, os, select, shutil, signal, subprocess, sys, termios, time
import numpy as np

PORT, N = "/dev/ttyUSB0", 30
ORDER = "GRB"                     # strip's byte order (WS2812B); magenta showed as cyan with RGB
GAMMA = 2.4                       # LEDs are linear, the eye isn't: 1 = off; raise if the strip looks washed out
ap = argparse.ArgumentParser(
    description="Drive the SP616E LED strip with the PC's audio. Press M on the controller "
                "first (AmbiBox mode). Ctrl+C, kill or closing the terminal turns the strip off.",
    formatter_class=argparse.RawDescriptionHelpFormatter,
    epilog="""modes:
  pulse     whole strip follows the music; 13 looks rotate every --interval s
  beat      one color, brightness follows the music, color jumps on hits
  vu        bar graph green -> yellow -> red with a falling peak dot
  spectrum  one LED per frequency band, bass (red) to treble (violet)

examples:
  uv run --script sp616e-music.py                        # no args = beat --bass
  uv run --script sp616e-music.py pulse                  # looks change every 10 s
  uv run --script sp616e-music.py pulse --interval 3     # cycle the looks faster
  uv run --script sp616e-music.py pulse --color 0,120,250  # fixed color (R,G,B, 0-250)
  uv run --script sp616e-music.py beat                   # color jumps on loud hits
  uv run --script sp616e-music.py beat --bass            # only kick/bass (<150 Hz) changes it
  uv run --script sp616e-music.py beat --bass 100 --threshold 0.9  # only strong low kicks
  uv run --script sp616e-music.py beat --threshold 0.6   # change color more often
  uv run --script sp616e-music.py vu
  uv run --script sp616e-music.py spectrum

note: put the mode before --bass (otherwise --bass tries to read the mode as HZ).
tuning knobs (attack/release, dB range, peak fall, ...) are constants at the top of the file.""")
ap.add_argument("mode", nargs="?", default="beat", choices=("pulse", "beat", "vu", "spectrum"))
ap.add_argument("--interval", type=float, default=10, help="pulse: seconds per color/effect")
ap.add_argument("--color", help="pulse: fixed R,G,B (0-250) instead of rotating")
ap.add_argument("--threshold", type=float, default=0.8, help="beat: level 0..1 that changes the color")
ap.add_argument("--bass", type=float, nargs="?", const=150, metavar="HZ",
                help="beat: detect hits only below HZ (default 150 when given), e.g. kick drum")
args = ap.parse_args(sys.argv[1:] or ["beat", "--bass"])   # no args at all = beat --bass
if args.interval <= 0:
    ap.error("--interval must be > 0")
if not 0 < args.threshold < 1:
    ap.error("--threshold must be between 0 and 1")
if args.bass is not None and not 20 <= args.bass <= 1000:
    ap.error("--bass must be between 20 and 1000 Hz")
mode = args.mode
color = tuple(int(c) for c in args.color.split(",")) if args.color else None

RATE, CHUNK = 44100, 735          # 60 frames/s
FPS = 60                          # max frames sent to the strip per second
ATTACK, RELEASE = 0.6, 0.12       # ponytail: tuning knobs; raise RELEASE for snappier fade
PEAK_DECAY = 0.995                # auto-gain: loudest recent level slowly forgotten
FLOOR = 0.0                       # pulse: minimum brightness; 0 = dark in silence
VU_CURVE = 0.8                    # vu: <1 lifts quiet parts, >1 makes the bar jumpier
BEAT_GAP = 0.15                   # beat: min seconds between color changes
BASS_SIZE = 1024                  # beat --bass: FFT window (~23 ms, 43 Hz per bin)
BEAT_REARM = 0.7                  # beat: level must fall below threshold * this to re-arm
PEAK_FALL = 6                     # vu: frames per LED the peak dot drops
FFT_SIZE = 2048                   # spectrum: window (~46 ms, 21.5 Hz per bin)
F_LO, F_HI = 50, 16000            # spectrum: band range, log-spaced over N LEDs
DB_RANGE = 35                     # spectrum: dB below the recent peak that maps to dark
SPEC_CURVE = 1.5                  # spectrum: >1 darkens weak bands, more contrast


def envelope(level, env, peak, curve):
    """level >= 0 (scalar or per-band array) -> (env 0..1, new peak). Auto-gained, smoothed."""
    peak = np.maximum(np.maximum(level, peak * PEAK_DECAY), 1e-4)
    target = (level / peak) ** curve
    return env + (target - env) * np.where(target > env, ATTACK, RELEASE), peak


def vu_color(i):
    """LED i of N: green, then yellow, then red at the top."""
    f = i / (N - 1)
    return (0, 200, 0) if f < 0.6 else (220, 160, 0) if f < 0.85 else (250, 0, 0)


def vu_frame(lit, hold):
    px = [vu_color(i) if i < lit else (0, 0, 0) for i in range(N)]
    if hold > 0:
        px[min(hold, N) - 1] = (250, 250, 250)
    return px


def band_edges():
    """N+1 FFT-bin edges, log-spaced F_LO..F_HI, each band at least one bin wide."""
    e = np.round(np.geomspace(F_LO, F_HI, N + 1) * FFT_SIZE / RATE).astype(int)
    for i in range(1, N + 1):
        e[i] = max(e[i], e[i - 1] + 1)   # ponytail: low bands get 1 bin; raise FFT_SIZE for finer bass
    return e


HUES = [colorsys.hsv_to_rgb(0.8 * i / (N - 1), 1, 1) for i in range(N)]


def spectrum_frame(v):
    return [tuple(round(250 * c * x) for c in h) for h, x in zip(HUES, v)]


def hsv(h, v=1.0):
    return tuple(round(250 * c * v) for c in colorsys.hsv_to_rgb(h % 1, 1, 1))


def rnd(i, k):
    """Deterministic pseudo-random 0..1 for LED i at step k (same inputs, same value)."""
    return ((i * 73856093) ^ (k * 19349663)) % 1000 / 1000


def mix(c1, c2, f):
    return tuple(round(x + (y - x) * f) for x, y in zip(c1, c2))


# pulse looks: (base hue h, time t) -> N colors at full brightness; beat scales them.
LOOKS = [
    lambda h, t: [hsv(h)] * N,                                         # solid
    lambda h, t: [hsv(h + i / N) for i in range(N)],                   # rainbow
    lambda h, t: [hsv(h + i / N + t * 0.25) for i in range(N)],        # rainbow scrolling
    lambda h, t: [hsv(h + 0.5 * ((i // 3) % 2)) for i in range(N)],    # two complementary colors, blocks of 3
    lambda h, t: [hsv(h + 0.33 * i / (N - 1)) for i in range(N)],      # gradient to a neighbour hue
    lambda h, t: [hsv(h + 0.5 * ((i + int(t * 8)) % 6 < 3)) for i in range(N)],  # two colors marching
    lambda h, t: [hsv(h + abs(i - (N - 1) / 2) / N) for i in range(N)],              # rainbow mirrored from the center
    lambda h, t: [hsv(h, max(0.0, 1 - ((t * N / 2 - i) % N) / 8)) for i in range(N)],  # comet with an 8-LED tail
    lambda h, t: [hsv(h + i / (3 * N), 0.5 + 0.5 * math.sin(2 * math.pi * (i / 10 - t))) for i in range(N)],  # wave
    lambda h, t: [hsv(h + 0.5) if rnd(i, int(t * 12)) < 0.12 else hsv(h, 0.15) for i in range(N)],  # sparkle
    lambda h, t: [hsv(0.08 * rnd(i, 7), 0.4 + 0.6 * rnd(i, int(t * 15))) for i in range(N)],     # fire (ignores h)
    lambda h, t: [mix(hsv(h), hsv(h + 0.5), 0.5 + 0.5 * math.sin(t * 2))] * N,                    # cross-fade two colors
    lambda h, t: [hsv(h + 0.5 * ((i < N // 2) != (int(t * 2) % 2 == 0))) for i in range(N)],     # halves swapping
]


def pulse_look(t):
    """Look and hue for time t: next look and a new hue (golden-ratio step) every interval."""
    k = int(t // args.interval)
    return LOOKS[k % len(LOOKS)], k * 0.618


def encode(px):
    px = [[round(250 * (min(250, x) / 250) ** GAMMA) for x in c] for c in px]
    return b"".join(bytes(c["RGB".index(ch)] for ch in ORDER) for c in px) + b"\xff"


assert envelope(0.5, 0.0, 0.5, 2)[0] > 0.5               # a loud hit lights up fast
assert vu_frame(0, 0) == [(0, 0, 0)] * N                 # silence: dark
assert vu_frame(N, N)[0] == (0, 200, 0) and vu_frame(N, N)[-1] == (250, 250, 250)
assert encode([(250, 0, 125)]) == bytes([0, 250, 47, 0xFF])    # RGB -> GRB, half brightness -> 47 (gamma)
assert all(np.diff(band_edges()) >= 1) and band_edges()[-1] <= FFT_SIZE // 2
assert all(len(f(0.3, 1.7)) == N for f in LOOKS)
assert pulse_look(0)[0] is LOOKS[0] and pulse_look(args.interval)[0] is LOOKS[1]

fd = os.open(PORT, os.O_RDWR | os.O_NOCTTY)
a = termios.tcgetattr(fd)
a[0] = a[1] = a[3] = 0
a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
a[4] = a[5] = termios.B115200
termios.tcsetattr(fd, termios.TCSANOW, a)

# capture what plays on the default output: parec (pulseaudio-utils) if present, else
# pw-record (always ships with PipeWire, e.g. Bazzite). Both: mono s16le raw on stdout.
if shutil.which("parec"):
    cmd = ["parec", "-d", "@DEFAULT_MONITOR@", "--format=s16le", "--channels=1",
           f"--rate={RATE}", "--raw", "--latency-msec=20"]
else:
    cmd = ["pw-record", "-P", "{ stream.capture.sink=true }", "--format", "s16", "--channels", "1",
           "--rate", str(RATE), "--latency", "20ms", "--raw", "-"]
rec = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)
# Ctrl+C already raises KeyboardInterrupt; make kill/closed terminal also reach `finally` (strip off)
for sig in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, lambda *_: sys.exit(0))
env, peak, hold, tick = 0.0, 1e-4, 0, 0
buf, window, edges = np.zeros(FFT_SIZE), np.hanning(FFT_SIZE), band_edges()
spec_env, spec_peak = np.zeros(N), -60.0
t0, carry, last_tx = time.monotonic(), b"", 0.0
beat_hue, armed, last_beat = 0.0, True, 0.0
benv, bpeak = 0.0, 1e-4
bass_window = np.hanning(BASS_SIZE)
bass_bins = max(2, round((args.bass or 0) * BASS_SIZE / RATE) + 1)   # bins 1..cutoff (skip DC)
try:
    while True:
        # paused/idle output: PipeWire suspends the sink and parec sends nothing,
        # so feed silence instead of blocking with the last frame frozen on the strip
        if select.select([rec.stdout], [], [], 0.1)[0]:   # 100 ms without audio = silence
            data = os.read(rec.stdout.fileno(), CHUNK * 2)
            if not data:
                break                    # parec exited
            data = carry + data
            cut = len(data) // 2 * 2         # keep a split sample's odd byte for the next read
            chunk, carry = data[:cut], data[cut:]
            if not chunk:
                continue
        else:
            chunk = bytes(CHUNK * 2)
        s = np.frombuffer(chunk, dtype=np.int16) / 32768
        if mode == "spectrum" or args.bass:
            buf = np.concatenate((buf[len(s):], s))
        if mode == "spectrum":
            mag = np.abs(np.fft.rfft(buf * window))
            db = 20 * np.log10(np.add.reduceat(mag, edges)[:N] / np.diff(edges) + 1e-9)
            spec_peak = max(db.max(), spec_peak - 0.05)  # global auto-gain, dB
            target = np.clip((db - spec_peak + DB_RANGE) / DB_RANGE, 0, 1) ** SPEC_CURVE
            spec_env += (target - spec_env) * np.where(target > spec_env, ATTACK, RELEASE)
            px = spectrum_frame(spec_env)
        else:
            level = float(np.sqrt(np.mean(s * s)))
            if mode == "beat":
                env, peak = envelope(level, env, peak, 2)
                e = float(env)
                if args.bass:                # trigger on the lows only; brightness still uses everything
                    low = np.abs(np.fft.rfft(buf[-BASS_SIZE:] * bass_window))[1:bass_bins]
                    benv, bpeak = envelope(float(np.sqrt(np.sum(low * low))), benv, bpeak, 2)
                    trig = float(benv)
                else:
                    trig = e
                if armed and trig > args.threshold and time.monotonic() - last_beat > BEAT_GAP:
                    beat_hue, armed, last_beat = beat_hue + 0.618, False, time.monotonic()
                elif trig < args.threshold * BEAT_REARM:
                    armed = True             # must drop back down before the next change
                px = [hsv(beat_hue, e)] * N
            elif mode == "pulse":
                env, peak = envelope(level, env, peak, 2)    # squared: beats stand out
                b = FLOOR + (1 - FLOOR) * float(env)
                if color:
                    base = [color] * N
                else:
                    t = time.monotonic() - t0
                    look, h = pulse_look(t)
                    base = look(h, t)
                px = [tuple(round(c * b) for c in p) for p in base]
            else:
                env, peak = envelope(level, env, peak, VU_CURVE)
                lit = round(float(env) * N)
                tick += 1
                if lit >= hold:
                    hold, tick = lit, 0
                elif tick >= PEAK_FALL:
                    hold, tick = hold - 1, 0
                px = vu_frame(lit, hold)
        now = time.monotonic()
        if now - last_tx >= 1 / FPS:          # reads can outpace 60/s; 115200 baud fits ~120 frames/s
            os.write(fd, encode(px))
            last_tx = now
except KeyboardInterrupt:
    pass
finally:
    rec.terminate()
    # strip off on exit. The controller drops a frame sent right on the heels of the
    # previous one (a signal can land just after a write), so let the line go idle first.
    for _ in range(3):                      # ponytail: belt and braces, one copy gets lost
        termios.tcdrain(fd)
        time.sleep(0.05)
        os.write(fd, encode([(0, 0, 0)] * N))
    termios.tcdrain(fd)
    time.sleep(0.1)
    os.close(fd)
