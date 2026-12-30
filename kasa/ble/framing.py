"""BCCP frame encoding used by the Tapo BLE onboarding service.

Every message on the GATT link is an 18-byte header followed by a JSON payload.
Only two header fields are populated: a big-endian length (payload + 2) at
offset 4 and a CRC32 at offset 12. The CRC is computed over the whole frame with
the CRC field preset to a fixed placeholder value.
"""

from __future__ import annotations

import struct
import zlib

from ..exceptions import KasaException

HEADER_LEN = 18
#: Largest payload the 16-bit length field can describe.
MAX_PAYLOAD = 0xFFFF - 2
_LENGTH_OFFSET = 4
_CRC_OFFSET = 12
_CRC_PLACEHOLDER = 0x5A6B7C8D


def _header(payload_len: int, crc: int) -> bytearray:
    header = bytearray(HEADER_LEN)
    struct.pack_into(">H", header, _LENGTH_OFFSET, payload_len + 2)
    struct.pack_into(">I", header, _CRC_OFFSET, crc)
    return header


def _crc(payload: bytes) -> int:
    return zlib.crc32(bytes(_header(len(payload), _CRC_PLACEHOLDER)) + payload)


def pack_frame(payload: bytes) -> bytes:
    """Return the frame carrying *payload*."""
    if len(payload) > MAX_PAYLOAD:
        raise KasaException(f"BLE payload of {len(payload)} bytes is too large")
    return bytes(_header(len(payload), _crc(payload))) + payload


def payload_length(header: bytes) -> int:
    """Return the payload length announced by a frame header."""
    if len(header) != HEADER_LEN:
        raise KasaException(f"BLE frame header must be {HEADER_LEN} bytes")
    (length,) = struct.unpack_from(">H", header, _LENGTH_OFFSET)
    if length < 2:
        raise KasaException(f"BLE frame header has an invalid length {length}")
    return length - 2


def verify_frame(header: bytes, payload: bytes) -> None:
    """Raise if the CRC in *header* does not match *payload*.

    The device fills the unused header bytes with values that are not covered
    by the checksum, so the check rebuilds a clean header from the length.
    """
    (crc,) = struct.unpack_from(">I", header, _CRC_OFFSET)
    expected = _crc(payload)
    if crc != expected:
        raise KasaException(
            f"BLE frame CRC mismatch: got {crc:08x}, expected {expected:08x}"
        )
