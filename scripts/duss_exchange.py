#!/usr/bin/env python3
"""Send one DUSS frame over a serial port and wait for its ACK.

exchange() and the names it uses, moved here unchanged from a firmware-upgrade
research tool (which now imports them from here), so that mod_common.py needs
only this small module.
"""

import struct
import time

from production_identity_wire import FrameDecoder, parse_frame, crc8, crc16

PC = 0x0A00
MAX_RX_BYTES = 1 << 20


def build_ack_response(parsed_frame, payload=b"\x00"):
    """Build an ACK (attrs=0xC0) for an incoming request (attrs=0x40)."""
    sender = parsed_frame["receiver"]
    receiver = parsed_frame["sender"]
    seq = parsed_frame["sequence"]
    cmd_set = parsed_frame["command_set"]
    cmd_id = parsed_frame["command"]
    frame_len = 11 + len(payload) + 2
    packet = bytearray(frame_len)
    packet[0] = 0x55
    struct.pack_into('<H', packet, 1, 0x0400 | frame_len)
    packet[3] = crc8(packet[:3])
    encode = lambda addr: ((addr & 7) << 5) | ((addr >> 8) & 31)
    packet[4] = encode(sender)
    packet[5] = encode(receiver)
    struct.pack_into('<H', packet, 6, seq)
    packet[8] = 0xC0
    packet[9] = cmd_set & 0xFF
    packet[10] = cmd_id & 0xFF
    packet[11:11 + len(payload)] = payload
    struct.pack_into('<H', packet, frame_len - 2, crc16(packet[:frame_len - 2]))
    return bytes(packet)


class UpgradeError(RuntimeError):
    """Stop the transaction; never automatically retry a modifying command."""


def exchange(serial_port, packet, timeout, clock=time.monotonic, report=print):
    """Send once, assemble CRC-checked frames, and require an exact matching ACK."""
    request = parse_frame(packet)
    if request is None:
        raise ValueError("Invalid outgoing DUSS frame")
    deadline = clock() + timeout
    sent = 0
    while sent < len(packet):
        if clock() >= deadline:
            raise UpgradeError("Serial write timed out; command state is unknown")
        count = serial_port.write(packet[sent:])
        if not isinstance(count, int) or not 0 < count <= len(packet) - sent:
            raise UpgradeError("Incomplete serial write; command state is unknown")
        sent += count
    decoder = FrameDecoder()
    received = 0
    while clock() < deadline:
        chunk = serial_port.read(min(4096, max(1, serial_port.in_waiting)))
        received += len(chunk)
        if received > MAX_RX_BYTES:
            raise UpgradeError("Serial receive limit reached without a matching ACK")
        for reply in decoder.feed(chunk):
            if (reply["sender"] == request["receiver"] and reply["receiver"] == PC
                    and reply["sequence"] == request["sequence"]
                    and reply["command_set"] == request["command_set"]
                    and reply["command"] == request["command"]
                    and reply["attributes"] == 0xC0):
                if not reply["payload"]:
                    raise UpgradeError("Matching ACK has no status byte")
                return reply["payload"]
            if reply["attributes"] == 0x40 and not reply.get("is_response"):
                ack = build_ack_response(reply)
                serial_port.write(ack)
            report(f"  [async] {reply['command_set']:02x}/{reply['command']:02x} "
                   f"from 0x{reply['sender']:04x} attrs=0x{reply['attributes']:02x} "
                   f"payload={reply['payload'].hex()}")
    raise UpgradeError("No matching ACK before timeout; command state is unknown, not retried")
