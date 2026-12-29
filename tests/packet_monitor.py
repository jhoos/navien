"""Check esphome/packet_monitor.py against log lines as ESPHome prints them.

Run from the repository root: python3 tests/packet_monitor.py
"""
import subprocess
import sys
from pathlib import Path

MONITOR = Path(__file__).parents[1] / "esphome" / "packet_monitor.py"
WATER = "F7 05 50 50 90 22 42 00 00 25 49 5C 5B 53 00 00 00 00 00 00 88 C2 00 20 02 00 00 00 21 03 99 08 00 02 00 00 00 00 00 00 87"


def with_checksum(frame, seed):
    result = 0xFF
    for byte in frame:
        result <<= 1
        if result > 0xFF:
            result = (result & 0xFF) ^ seed
        result ^= byte
    return bytes([*frame, result]).hex(" ").upper()


def change(offset, value):
    frame = bytearray.fromhex(WATER)[:-1]
    frame[offset] = value
    return with_checksum(frame, 0x4B)


def monitor(*frames):
    log = "".join(f"[12:00:00.123][I][navien.raw:265]: {way} 482113: {frame}\033[0m\n" for way, frame in frames)
    return subprocess.run([sys.executable, str(MONITOR)], input=log, text=True, encoding="utf-8",
                          stdout=subprocess.PIPE, check=True).stdout


out = monitor(("RX", WATER), ("RX", WATER))
assert "NEW PACKET: WATER_STATUS" in out and "CHANGES" not in out, out

out = monitor(("RX", WATER), ("RX", change(28, 0x22)))
assert "[unknown_28          ] 0x21 -> 0x22" in out, out

# Known bytes stay quiet, except the setpoint: 0x5C is 46.0 C, 0x62 is 49.0 C
out = monitor(("RX", WATER), ("RX", change(12, 0x60)))
assert "CHANGES" not in out, out
out = monitor(("RX", WATER), ("RX", change(11, 0x62)))
assert "SET_TEMP CHANGED: 46.0°C/115°F -> 49.0°C/120°F" in out and "UNKNOWN FIELD" not in out, out

# Named for the NHB-H only, so still unknown on this NPE
out = monitor(("RX", WATER), ("RX", change(35, 0x30)))
assert "exhaust_temp" in out, out

# A corrupted frame is reported, and the next good one is not compared with it
out = monitor(("RX", WATER), ("RX", WATER.replace("21 03", "22 03")), ("RX", WATER))
assert "BAD LENGTH OR CHECKSUM (RX)" in out and "CHANGES" not in out, out

out = monitor(("TX", "F7 05 0F 50 10 0C 4F 00 0A 00 00 00 00 00 00 00 00 00 CE"),
              ("RX", "F7 05 0F 50 10 0C 4F 00 00 00 00 08 00 00 00 00 00 00 EE"),
              ("TX", with_checksum(bytes.fromhex("F7050F50100C4F000A620010000000000000"), 0x62)),
              ("RX", with_checksum(bytes.fromhex("F7050F50100C4F0000000000000000000001"), 0x62)))
assert "COMMAND SENT: TURN_ON\n" in out and "COMMAND RECEIVED: RECIRC_ON\n" in out, out
assert "SENT: TURN_ON + SET_DHW_TEMP(49.0°C/120°F) + RECIRC_OFF" in out, out
assert "UNKNOWN CONTROL COMMAND RECEIVED" in out, out

print("PASS: packet monitor")
