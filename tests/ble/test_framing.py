import pytest

from kasa.ble.framing import (
    HEADER_LEN,
    MAX_PAYLOAD,
    pack_frame,
    payload_length,
    verify_frame,
)
from kasa.exceptions import KasaException

# A frame received from an L430C (fw 1.0.9) during login.
REAL_FRAME = bytes.fromhex("0000000000b30000000000006cc1add40000") + (
    b'{"result":{"si":"YPmxio+4wJailOaidQJLkw==","proof":"OVklwmokIC2cX3JGOCkh+pV2foUQ'
    b'lB7p3NBn6lxmHo+WDDjlCtDC+S7RgJbZSKPwB/4Xc6eS3xmPOf0kprqkBA==","state":4,"type":0}'
    b',"error_code":0}'
)


def test_real_frame_crc():
    header, payload = REAL_FRAME[:HEADER_LEN], REAL_FRAME[HEADER_LEN:]
    assert payload_length(header) == len(payload)
    verify_frame(header, payload)


def test_pack_frame_matches_device_encoding():
    assert pack_frame(REAL_FRAME[HEADER_LEN:]) == REAL_FRAME


def test_corrupt_frame_rejected():
    header, payload = REAL_FRAME[:HEADER_LEN], bytearray(REAL_FRAME[HEADER_LEN:])
    payload[0] ^= 0xFF
    with pytest.raises(KasaException, match="CRC"):
        verify_frame(header, bytes(payload))


def test_oversized_payload_rejected():
    assert len(pack_frame(b"x" * MAX_PAYLOAD)) == HEADER_LEN + MAX_PAYLOAD
    with pytest.raises(KasaException, match="too large"):
        pack_frame(b"x" * (MAX_PAYLOAD + 1))


@pytest.mark.parametrize("length", [0, 1])
def test_invalid_length_rejected(length):
    header = bytearray(HEADER_LEN)
    header[5] = length
    with pytest.raises(KasaException, match="invalid length"):
        payload_length(bytes(header))
