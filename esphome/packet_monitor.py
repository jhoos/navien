#!/usr/bin/env python3
"""
Navien Packet Monitor
Reads ESPHome logs with raw RS-485 frames (the raw_capture switch, log tag
navien.raw) from stdin, and only reports changes in unknown/undefined bytes.
"""

import sys
import re
import argparse
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PROTO_HEADER = Path(__file__).with_name("components") / "navien" / "navien_proto.h"

HDR_SIZE = 6
SRC_STATUS = 0x50
SRC_CONTROL = 0x0F
DST_WATER = 0x50
DST_GAS = 0x0F
DIR_STATUS = 0x90
SYS_TYPE_NHB_H = 0x04

# Named in navien_proto.h, but only understood on the NHB-H
NHB_H_ONLY = {"exhaust_temp", "dhw_boiler_set_temp"}

# The number is the device uptime in ms. Partial frames ("RX (incomplete)" etc.)
# don't match, so they are passed through like any other log line.
RAW_LINE = re.compile(r'navien\.raw.*?: (RX|TX) (\d+): ((?:[0-9A-F]{2} ?)+)')


def load_fields(struct: str) -> List[str]:
    """Read the field names of a payload struct from navien_proto.h, in byte order."""
    text = re.sub(r'/\*.*?\*/|//[^\n]*', '', PROTO_HEADER.read_text(), flags=re.S)
    body = re.search(r'typedef struct \{([^{}]*)\}\s*' + struct + ';', text)
    if not body:
        sys.exit(f"{struct} not found in {PROTO_HEADER}")
    return re.findall(r'uint8_t\s+(\w+)\s*;', body.group(1))


def checksum(data: bytes, seed: int) -> int:
    """See doc/checksum.md."""
    result = 0xFF
    for byte in data:
        result <<= 1
        if result > 0xFF:
            result = (result & 0xFF) ^ seed
        result ^= byte
    return result


def is_valid(packet: bytes) -> bool:
    if len(packet) <= HDR_SIZE or len(packet) != HDR_SIZE + packet[5] + 1:
        return False
    seed = 0x4B if packet[2] == SRC_STATUS else 0x62
    return checksum(packet[:-1], seed) == packet[-1]


def to_hex(packet: bytes) -> str:
    return ' '.join(f'{b:02X}' for b in packet)


def temp(value: int) -> str:
    """Setpoints are in half degrees Celsius."""
    return f"{value / 2:.1f}°C/{round(value * 0.9 + 32)}°F"


def command_name(packet: bytes) -> Optional[str]:
    """
    Name a control packet (layout in navien_proto.h, above CMD_POWER_ON).
    Returns None if it has anything in it that we don't know.
    """
    body = packet[HDR_SIZE:-1]
    if body == bytes([0x4A, 0x00, 0x01]):
        return "NAVILINK_PRESENT"
    # Seen in a capture, with 0xD9 in a byte that is 0 in every other command
    if body == bytes([0x4F, 0, 0, 0, 0, 0x08, 0xD9, 0, 0, 0, 0, 0]):
        return "RECIRC_ON (with 0xD9)"
    if len(body) != 12 or body[0] != 0x4F or body[1] or any(body[6:]):
        return None

    power, dhw, sh, flags = body[2:6]
    if power not in (0x00, 0x0A, 0x0B) or flags & ~0x19:
        return None
    parts = []
    if power:
        parts.append("TURN_ON" if power == 0x0A else "TURN_OFF")
    if dhw:
        parts.append(f"SET_DHW_TEMP({temp(dhw)})")
    if sh:
        parts.append(f"SET_SH_TEMP({temp(sh)})")
    if flags & 0x01:
        parts.append("HOT_BUTTON")
    if flags & 0x08:
        parts.append("RECIRC_ON")
    if flags & 0x10:
        parts.append("RECIRC_OFF")
    return " + ".join(parts) or "RELEASE (nothing requested)"


class PacketMonitor:
    def __init__(self, verbose: bool = False, show_gas: bool = True, show_water: bool = True):
        self.packet_history: Dict[Tuple, bytes] = {}
        self.verbose = verbose
        self.show_gas = show_gas
        self.show_water = show_water
        self.water_fields = load_fields("WATER_DATA")
        self.gas_fields = load_fields("GAS_DATA")

    def unknown_bytes(self, packet: bytes) -> Dict[int, str]:
        """Offsets and names of the payload bytes whose meaning we don't know."""
        names: List[str] = []
        if packet[4] == DIR_STATUS and packet[3] == DST_WATER:
            names = self.water_fields
        elif packet[4] == DIR_STATUS and packet[3] == DST_GAS:
            names = self.gas_fields

        unknown = {}
        for offset in range(HDR_SIZE, len(packet) - 1):
            index = offset - HDR_SIZE
            name = names[index] if index < len(names) else f"unknown_{offset:02d}"
            if name.startswith("unknown") or (name in NHB_H_ONLY and packet[1] != SYS_TYPE_NHB_H):
                unknown[offset] = name
        return unknown

    def packet_name(self, packet: bytes) -> str:
        src, dst, direction = packet[2:5]
        if direction == DIR_STATUS and dst == DST_WATER:
            return "WATER_STATUS"
        if direction == DIR_STATUS and dst == DST_GAS:
            return "GAS_STATUS"
        return f"UNKNOWN(src=0x{src:02X}, dst=0x{dst:02X}, direction=0x{direction:02X})"

    def process_control(self, way: str, packet: bytes) -> None:
        """TX is what this device sent, RX what another controller (e.g. a NaviLink) sent."""
        who = "SENT" if way == "TX" else "RECEIVED"
        name = command_name(packet)
        if name is None:
            print(f"\n⚠️  UNKNOWN CONTROL COMMAND {who}")
            print(f"   Full: {to_hex(packet)}")
            print(f"   Length: {len(packet)} bytes")
        elif name == "NAVILINK_PRESENT":
            # Sent several times a second, so only report the first one
            if (way, name) not in self.packet_history:
                print(f"\n💓 ALIVE PACKET {who}: {to_hex(packet)}")
                self.packet_history[(way, name)] = packet
        else:
            print(f"\n✅ CONTROL COMMAND {who}: {name}")

    def process_packet(self, way: str, packet: bytes) -> None:
        """Process a complete packet and report changes in unknown fields."""
        # Frames are logged before the checksum check, so corrupted ones show up too
        if not is_valid(packet):
            print(f"\n❌ BAD LENGTH OR CHECKSUM ({way}): {to_hex(packet)}")
            return

        name = self.packet_name(packet)
        if (name == "WATER_STATUS" and not self.show_water) or (name == "GAS_STATUS" and not self.show_gas):
            return

        if self.verbose:
            print(f"📦 {way} {name if packet[2] != SRC_CONTROL else 'CONTROL'}: {to_hex(packet)}")

        if packet[2] == SRC_CONTROL:
            self.process_control(way, packet)
            return

        # Source, destination, direction and length
        key = (*packet[2:5], len(packet))
        previous = self.packet_history.get(key)
        self.packet_history[key] = packet
        if previous is None:
            print(f"\n🆕 NEW PACKET: {name} (src=0x{packet[2]:02X}, len={len(packet)})")
            print(f"   Full: {to_hex(packet)}")
            return

        if name == "WATER_STATUS":
            offset = HDR_SIZE + self.water_fields.index("dhw_set_temp")
            if previous[offset] != packet[offset]:
                print(f"\n🌡️  SET_TEMP CHANGED: {temp(previous[offset])} -> {temp(packet[offset])}")

        changes = [(field, previous[i], packet[i])
                   for i, field in self.unknown_bytes(packet).items() if previous[i] != packet[i]]
        if changes:
            print(f"\n📝 UNKNOWN FIELD CHANGES in {name} (src=0x{packet[2]:02X}):")
            for field, old, new in changes:
                print(f"   [{field:20s}] 0x{old:02X} -> 0x{new:02X} "
                      f"(dec: {old:3d} -> {new:3d}, bin: {old:08b} -> {new:08b})")

    def run(self) -> None:
        """Main loop - read from stdin and process packets."""
        print("🔍 Navien Packet Monitor (Unknown Fields Only)")
        print("=" * 70)

        for line in sys.stdin:
            match = RAW_LINE.search(line)
            if match:
                self.process_packet(match.group(1), bytes.fromhex(match.group(3)))
            else:
                print(line.rstrip())

        print("\n" + "=" * 70)
        print(f"🏁 Tracked {len(self.packet_history)} unique packet types.")


def parse_args():
    parser = argparse.ArgumentParser(
        description='Monitor Navien packet dumps and report changes in unknown fields.'
    )
    parser.add_argument('--verbose', '-v', action='store_true',
                        help='Log all packets, not just changes')
    parser.add_argument('--gas', action='store_true', dest='show_gas', default=True,
                        help='Show gas packets (default)')
    parser.add_argument('--no-gas', action='store_false', dest='show_gas',
                        help='Hide gas packets')
    parser.add_argument('--water', action='store_true', dest='show_water', default=True,
                        help='Show water packets (default)')
    parser.add_argument('--no-water', action='store_false', dest='show_water',
                        help='Hide water packets')
    return parser.parse_args()


if __name__ == '__main__':
    sys.stdout.reconfigure(line_buffering=True)
    args = parse_args()
    monitor = PacketMonitor(
        verbose=args.verbose,
        show_gas=args.show_gas,
        show_water=args.show_water
    )
    try:
        monitor.run()
    except KeyboardInterrupt:
        print("\n\n⚠️  Interrupted by user")
        sys.exit(0)
