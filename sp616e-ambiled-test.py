# AmbiLED test at one baud: red, green, blue, 5s each. usage: sp616e-ambiled-test.py <port> <n_leds> <baud>
import sys, time, os, termios
port, n, baud = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
fd = os.open(port, os.O_RDWR | os.O_NOCTTY)
a = termios.tcgetattr(fd)
a[0] = a[1] = a[3] = 0
a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
a[4] = a[5] = getattr(termios, f"B{baud}")
termios.tcsetattr(fd, termios.TCSANOW, a)
for name, rgb in [("vermelho", (250,0,0)), ("verde", (0,250,0)), ("azul", (0,0,250))]:
    print(name, flush=True)
    end = time.time() + 5
    while time.time() < end:
        os.write(fd, bytes(rgb) * n + b"\xff"); time.sleep(0.05)
os.close(fd)
