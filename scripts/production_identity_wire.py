#!/usr/bin/env python3
"""Pure bounded framing helpers for the fixed Ronin 4D identity query; no I/O.

Cross-checked by validate_production_identity_packet.py against the original
10.02.02.37 packer/parser and libduml_util CRC code/tables. See
docs/production-identity-packet.md. Parsing is limited to unencrypted v1 frames.
This module establishes framing, not camera reachability or authorization.
"""
import struct

PC0 = 0x0A00
SYSTEM = 0x0801
MIN_FRAME = 13
MAX_FRAME = 1023
MAX_BUFFER = 4096


def _table(polynomial):
    values = []
    for value in range(256):
        for _ in range(8):
            value = (value >> 1) ^ (polynomial if value & 1 else 0)
        values.append(value)
    return tuple(values)


# Every generated entry is checked against the shipped tables by the validator.
CRC8_TABLE = _table(0x8C)
CRC16_TABLE = _table(0x8408)


def crc8(data, seed=0x77):
    value = seed & 0xFF
    for byte in data:
        value = CRC8_TABLE[value ^ byte]
    return value


def crc16(data, seed=0x3692):
    value = seed & 0xFFFF
    for byte in data:
        value = (value >> 8) ^ CRC16_TABLE[(value ^ byte) & 0xFF]
    return value


def build_identity_request(sequence: int) -> bytes:
    """Build only PC0 -> system, set0/cmdff, empty payload, attributes0x40."""
    if type(sequence) is not int or not 0 <= sequence <= 0xFFFF:
        raise ValueError('Sequence must be a 16-bit unsigned integer')
    packet = bytearray(b'\x55\x0d\x04\0\x0a\x28\0\0\x40\0\xff\0\0')
    packet[3] = crc8(packet[:3])
    struct.pack_into('<H', packet, 6, sequence)
    struct.pack_into('<H', packet, 11, crc16(packet[:11]))
    return bytes(packet)


def parse_frame(raw: bytes):
    """Return a validated complete plain-v1 frame, or None; no stream repair."""
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise TypeError('Frame must be bytes-like')
    if not MIN_FRAME <= len(raw) <= MAX_FRAME or raw[0] != 0x55:
        return None
    length_version = struct.unpack_from('<H', raw, 1)[0]
    if length_version & 0xFC00 != 0x0400 or length_version & 0x3FF != len(raw):
        return None
    if crc8(raw[:3]) != raw[3] or crc16(raw[:-2]) != struct.unpack_from('<H', raw, len(raw)-2)[0]:
        return None
    if raw[8] & 0x0F:
        return None  # No optional encryption/transform modes are implemented.
    packet = bytes(raw)
    unpack_address = lambda value: ((value & 31) << 8) | (value >> 5)
    return {'sender': unpack_address(packet[4]), 'receiver': unpack_address(packet[5]),
            'sequence': struct.unpack_from('<H', packet, 6)[0], 'attributes': packet[8],
            'command_set': packet[9], 'command': packet[10], 'payload': packet[11:-2],
            'frame': packet, 'is_response': bool(packet[8] & 0x80)}


def matches_identity_response(parsed, sequence: int) -> bool:
    """Exact source/destination/sequence/command and expected response attributes."""
    return bool(parsed and parsed['sender'] == SYSTEM and parsed['receiver'] == PC0
                and parsed['sequence'] == sequence and parsed['command_set'] == 0
                and parsed['command'] == 0xFF and parsed['attributes'] == 0xC0
                and parsed['is_response'])


class FrameDecoder:
    """Bounded incremental plain-v1 decoder; accepts at most 4096 bytes per feed.

    Invalid bytes are discarded while seeking a valid header. Incomplete frames
    remain buffered. No method reads, writes, opens or configures a transport.
    """
    def __init__(self):
        self._buffer = bytearray()
        self.discarded_bytes = 0

    @property
    def buffered_bytes(self):
        return len(self._buffer)

    def feed(self, chunk: bytes):
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError('Chunk must be bytes-like')
        if len(chunk) > MAX_BUFFER:
            raise ValueError('Chunk exceeds the 4096-byte decoder input bound')
        self._buffer.extend(chunk)
        frames = []
        while self._buffer:
            start = self._buffer.find(0x55)
            if start == -1:
                self.discarded_bytes += len(self._buffer)
                self._buffer.clear()
                break
            if start:
                self.discarded_bytes += start
                del self._buffer[:start]
            if len(self._buffer) < 4:
                break
            length_version = struct.unpack_from('<H', self._buffer, 1)[0]
            length = length_version & 0x3FF
            if length_version & 0xFC00 != 0x0400 or length < MIN_FRAME or crc8(self._buffer[:3]) != self._buffer[3]:
                del self._buffer[0]
                self.discarded_bytes += 1
                continue
            if len(self._buffer) < length:
                break
            frame = parse_frame(self._buffer[:length])
            if frame is None:
                del self._buffer[0]
                self.discarded_bytes += 1
                continue
            frames.append(frame)
            del self._buffer[:length]
        assert len(self._buffer) < MAX_FRAME
        return frames
