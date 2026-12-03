#!/usr/bin/env python3
"""DUSS v1 reboot command framing for Ronin 4D; pure host code, no I/O.

Traced from libupgrade_product.so trigger_up_center_reboot_standard_v1 (VA 0xa6b8).
The reboot command uses msg_id=0x0b with a 14-byte payload. The wire format matches
the proven identity (0x00/0xFF) and debug bridge (0x00/0x70) packets.

IMPORTANT: The DUSS reboot message only carries reboot_type (cold/poweroff/powersave).
The reboot_mode (normal/recovery) is an internal camera state at dji_sys handler
context+0x90, set by the SysMode state machine during the upgrade flow. Sending
this command from USB will trigger a NORMAL reboot, not a recovery reboot. See
docs/recovery-boot-mechanism.md F095 for details.

The command is still useful for:
  - Triggering a reboot after UNRD boot.mode has been set by other means
  - Testing DUSS command delivery to the camera's upgrade service
  - USB traffic correlation during DJI Assistant captures
"""
import struct
from production_identity_wire import PC0, SYSTEM, crc8, crc16

COLD_REBOOT_PEER = 0x0506


def _encode_address(addr):
    return ((addr & 0xFF) << 5) | ((addr >> 8) & 0x1F)


def build_reboot_request(sequence, reboot_type=1, target=COLD_REBOOT_PEER):
    """Build a DUSS v1 reboot command frame.

    reboot_type: 1=cold reboot, 2=poweroff, 3=powersave
    target: DUSS host address of the reboot target (default 0x0506 from upgrade.json)
    """
    if type(sequence) is not int or not 0 <= sequence <= 0xFFFF:
        raise ValueError('Sequence must be a 16-bit unsigned integer')
    if reboot_type not in (1, 2, 3):
        raise ValueError('reboot_type must be 1 (cold), 2 (poweroff), or 3 (powersave)')

    # Internal message struct fields (from disassembly):
    #   msg_id = 0x0b, flags = 0x20, msg_len = 0x0e (14 bytes payload)
    #   payload: uint16 reboot_ctrl (byte[1]=reboot_type), uint32 timeout_ms=1000, 8 bytes zero
    #
    # The DUSS v1 wire frame encodes this as:
    #   command_set = 0x00 (system commands)
    #   command = 0x0b (reboot)
    #   payload = 14 bytes of the message payload
    payload = bytearray(14)
    struct.pack_into('<H', payload, 0, reboot_type << 8)  # reboot_ctrl: type at byte[1]
    struct.pack_into('<I', payload, 2, 1000)  # timeout_ms = 0x3e8

    frame_len = 11 + len(payload) + 2  # header + payload + crc16
    packet = bytearray(frame_len)
    packet[0] = 0x55
    struct.pack_into('<H', packet, 1, 0x0400 | frame_len)
    packet[3] = crc8(packet[:3])
    packet[4] = _encode_address(PC0)
    packet[5] = _encode_address(target)
    struct.pack_into('<H', packet, 6, sequence)
    packet[8] = 0x40  # request
    packet[9] = 0x00  # command_set
    packet[10] = 0x0b  # command (reboot)
    packet[11:11 + len(payload)] = payload
    struct.pack_into('<H', packet, frame_len - 2, crc16(packet[:frame_len - 2]))
    return bytes(packet)


def build_generic_request(sequence, target, command_set, command, payload=b''):
    """Build an arbitrary DUSS v1 request frame."""
    if type(sequence) is not int or not 0 <= sequence <= 0xFFFF:
        raise ValueError('Sequence must be a 16-bit unsigned integer')
    if len(payload) > 1000:
        raise ValueError('Payload too large')

    frame_len = 11 + len(payload) + 2
    packet = bytearray(frame_len)
    packet[0] = 0x55
    struct.pack_into('<H', packet, 1, 0x0400 | frame_len)
    packet[3] = crc8(packet[:3])
    packet[4] = _encode_address(PC0)
    packet[5] = _encode_address(target)
    struct.pack_into('<H', packet, 6, sequence)
    packet[8] = 0x40  # request
    packet[9] = command_set & 0xFF
    packet[10] = command & 0xFF
    packet[11:11 + len(payload)] = payload
    struct.pack_into('<H', packet, frame_len - 2, crc16(packet[:frame_len - 2]))
    return bytes(packet)


if __name__ == '__main__':
    pkt = build_reboot_request(1)
    print(f"Reboot frame ({len(pkt)} bytes): {pkt.hex()}")
    print()

    # Verify it parses back correctly
    from production_identity_wire import parse_frame
    parsed = parse_frame(pkt)
    if parsed:
        print(f"  sender:  {parsed['sender']:#06x} (PC0)")
        print(f"  receiver:{parsed['receiver']:#06x} (target)")
        print(f"  seq:     {parsed['sequence']}")
        print(f"  attrs:   {parsed['attributes']:#04x} (request)")
        print(f"  cmdset:  {parsed['command_set']:#04x}")
        print(f"  cmd:     {parsed['command']:#04x} (reboot)")
        print(f"  payload: {parsed['payload'].hex()}")
    else:
        print("  ERROR: frame failed to parse!")
