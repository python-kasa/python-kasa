import asyncio

import pytest

pytest.importorskip("bleak")

from kasa.ble.framing import HEADER_LEN, pack_frame  # noqa: E402
from kasa.ble.gatt import READ_CHAR_UUID, WRITE_CHAR_UUID, BleakLink  # noqa: E402
from kasa.exceptions import KasaException  # noqa: E402

from .test_framing import REAL_FRAME  # noqa: E402


class FakeBleakClient:
    """Bleak client returning a scripted byte stream in small reads."""

    def __init__(self, incoming: bytes, chunk: int = 7) -> None:
        self.writes: list[bytes] = []
        self.writing = False
        self.read_during_write = False
        self._incoming = [
            incoming[i : i + chunk] for i in range(0, len(incoming), chunk)
        ]

    async def write_gatt_char(self, uuid, data, response):
        assert uuid == WRITE_CHAR_UUID
        assert response is True
        self.writing = True
        await asyncio.sleep(0)
        self.writes.append(bytes(data))
        self.writing = False

    async def read_gatt_char(self, uuid):
        assert uuid == READ_CHAR_UUID
        self.read_during_write |= self.writing
        await asyncio.sleep(0)
        return self._incoming.pop(0) if self._incoming else b""


async def test_chunks_and_reassembles():
    client = FakeBleakClient(REAL_FRAME + REAL_FRAME)
    link = BleakLink(client)
    await link.start()
    try:
        await link.write_frame(b"x" * 40)
        assert [len(w) for w in client.writes] == [18, 18, 18, 4]
        assert b"".join(client.writes) == pack_frame(b"x" * 40)
        assert await link.read_frame() == REAL_FRAME[HEADER_LEN:]
        assert await link.read_frame() == REAL_FRAME[HEADER_LEN:]
    finally:
        await link.stop()
    assert not client.read_during_write


async def test_crc_failure_on_read():
    corrupt = bytearray(REAL_FRAME)
    corrupt[-2] ^= 0x01
    link = BleakLink(FakeBleakClient(bytes(corrupt)))
    await link.start()
    try:
        with pytest.raises(KasaException, match="CRC"):
            await link.read_frame()
        # The stream may be misaligned now, so the link refuses further use.
        with pytest.raises(KasaException, match="unusable"):
            await link.read_frame()
    finally:
        await link.stop()


async def test_cancelled_read_keeps_stream_aligned():
    """Regression: cancelling between header and payload misframed the stream."""
    release = asyncio.Event()

    class SlowClient(FakeBleakClient):
        async def read_gatt_char(self, uuid):
            if len(self._incoming) == 3 and not release.is_set():
                await release.wait()
            return await super().read_gatt_char(uuid)

    client = SlowClient(REAL_FRAME + REAL_FRAME, chunk=len(REAL_FRAME) // 3 + 1)
    link = BleakLink(client)
    await link.start()
    try:
        assert await link.read_frame() == REAL_FRAME[HEADER_LEN:]
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await link.read_frame()
        release.set()
        assert await link.read_frame() == REAL_FRAME[HEADER_LEN:]
    finally:
        await link.stop()


async def test_reports_failed_poller():
    class BrokenClient(FakeBleakClient):
        async def read_gatt_char(self, uuid):
            raise OSError("disconnected")

    link = BleakLink(BrokenClient(b""))
    await link.start()
    with pytest.raises(KasaException, match="stopped receiving") as exc_info:
        await link.read_frame()
    assert isinstance(exc_info.value.__cause__, OSError)
    await link.stop()


async def test_stop_wakes_waiting_reader():
    link = BleakLink(FakeBleakClient(b""))
    await link.start()
    reader = asyncio.create_task(link.read_frame())
    await asyncio.sleep(0.01)
    await link.stop()
    with pytest.raises(KasaException):
        await reader
