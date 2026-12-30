"""Hostile input, broken links and other edge cases found in review."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from kasa.ble import BleSetupSession
from kasa.ble.framing import HEADER_LEN
from kasa.exceptions import KasaException, _ConnectionError
from kasa.exceptions import TimeoutError as KasaTimeoutError

from .fakedevice import FakeDevice
from .test_framing import REAL_FRAME

pytest.importorskip("bleak")

from bleak.exc import BleakError  # noqa: E402

from kasa.ble import gatt  # noqa: E402
from kasa.ble.gatt import BleakLink, connect, open_session  # noqa: E402

from .test_gatt import FakeBleakClient  # noqa: E402


def _with_result(update):
    def tamper(reply: bytes) -> bytes:
        response = json.loads(reply)
        response.update(update)
        return json.dumps(response).encode()

    return tamper


@pytest.mark.parametrize(
    "error_code", [[], "x", None, True], ids=["list", "str", "none", "bool"]
)
async def test_malformed_error_code(error_code):
    """Regression: a list error code raised an unhashable TypeError."""
    device = FakeDevice()
    session = BleSetupSession(device)
    await session.login()
    device.tamper = _with_result({"error_code": error_code})
    with pytest.raises(KasaException, match="error code"):
        await session.get_device_info()


async def test_malformed_scan_list():
    """Regression: a non-list ap_list raised TypeError."""
    device = FakeDevice()
    session = BleSetupSession(device)
    await session.login()
    original = device._dispatch

    def dispatch(request):
        if request["method"] == "get_wireless_scan_info":
            return {"error_code": 0, "result": {"ap_list": 5, "sum": 1}}
        return original(request)

    device._dispatch = dispatch
    assert await session.wifi_scan() == []


async def test_scan_asks_for_refresh():
    """A device already on a network needs refresh to scan again."""
    device = FakeDevice()
    session = BleSetupSession(device)
    await session.login()
    await session.wifi_scan()
    scans = [r for r in device.requests if r["method"] == "get_wireless_scan_info"]
    assert scans[0]["params"] == {"start_index": 0, "refresh": 1}
    assert scans[1]["params"] == {"start_index": 2}


async def test_wait_for_wifi_polls_once_with_short_timeout():
    """Regression: a timeout shorter than the interval never polled."""
    device = FakeDevice()
    device.wifi_states = ["connected"]
    session = BleSetupSession(device)
    await session.login()
    status = await session.wait_for_wifi(timeout=0.01, interval=5)
    assert status["status"] == "connected"


async def test_wait_for_wifi_short_timeout_still_times_out():
    device = FakeDevice()
    device.wifi_states = ["connecting"]
    session = BleSetupSession(device)
    await session.login()
    with pytest.raises(KasaTimeoutError):
        await session.wait_for_wifi(timeout=0.01, interval=5)


def test_fresh_srp_client_keeps_password():
    """Regression: the login retry dropped a caller-supplied password."""
    from kasa.ble import srp

    client = srp.SrpClient(b"user", b"secret")
    fresh = client.fresh()
    assert fresh.username == b"user"
    assert fresh._password == b"secret"
    assert fresh.public != client.public


async def test_buffer_is_capped(monkeypatch):
    """Regression: a flooding device grew the receive buffer without bound."""
    monkeypatch.setattr(gatt, "_MAX_BUFFER", 64)
    # A header announcing a long frame, then more bytes than the limit.
    header = bytearray(HEADER_LEN)
    header[4:6] = (0xFFFF).to_bytes(2, "big")
    link = BleakLink(FakeBleakClient(bytes(header) + b"\x00" * 200, chunk=50))
    await link.start()
    try:
        with pytest.raises(_ConnectionError, match="more data"):
            await link.read_frame()
    finally:
        await link.stop()


async def test_bad_length_breaks_the_link():
    """Regression: a bad length header failed every later read the same way."""
    header = bytearray(HEADER_LEN)  # length field 0
    link = BleakLink(FakeBleakClient(bytes(header) + REAL_FRAME))
    await link.start()
    try:
        with pytest.raises(_ConnectionError, match="invalid length"):
            await link.read_frame()
        with pytest.raises(_ConnectionError, match="unusable"):
            await link.read_frame()
    finally:
        await link.stop()


async def test_interrupted_write_breaks_the_link():
    """Regression: a write cut off mid-frame left a partial frame behind."""
    never = asyncio.Event()

    class SlowClient(FakeBleakClient):
        async def write_gatt_char(self, uuid, data, response):
            await super().write_gatt_char(uuid, data, response)
            if len(self.writes) == 1:
                # The test suite patches asyncio.sleep, so block on an event.
                await never.wait()

    client = SlowClient(b"")
    link = BleakLink(client)
    await link.start()
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await link.write_frame(b"x" * 60)
        assert len(client.writes) == 1
        with pytest.raises(_ConnectionError, match="partly written"):
            await link.write_frame(b"y")
    finally:
        await link.stop()


@pytest.mark.parametrize(
    "error",
    [BleakError("gone"), OSError("gone")],
    ids=["bleak", "winrt-closed"],
)
async def test_write_errors_are_wrapped(error):
    """Regression: WinRT reports a dropped device as OSError, which escaped."""

    class BrokenClient(FakeBleakClient):
        async def write_gatt_char(self, uuid, data, response):
            raise error

    link = BleakLink(BrokenClient(b""))
    with pytest.raises(_ConnectionError, match="gone"):
        await link.write_frame(b"x")


async def test_externally_cancelled_poller():
    """Regression: a poller cancelled from outside leaked CancelledError."""
    link = BleakLink(FakeBleakClient(b""))
    await link.start()
    link._poller.cancel()
    with pytest.raises(_ConnectionError, match="stopped receiving"):
        await link.read_frame()
    await link.stop()


async def test_negotiated_mtu():
    acquire = AsyncMock()
    client = MagicMock()
    client._backend._acquire_mtu = acquire
    client.mtu_size = 517
    assert await gatt._negotiated_mtu(client) == 255
    acquire.assert_awaited_once()

    client = MagicMock(spec=["mtu_size"])
    client.mtu_size = 100
    assert await gatt._negotiated_mtu(client) == 100

    failing = MagicMock()
    failing._backend._acquire_mtu = AsyncMock(side_effect=OSError)
    type(failing).mtu_size = property(lambda self: (_ for _ in ()).throw(OSError()))
    assert await gatt._negotiated_mtu(failing) == gatt._DEFAULT_MTU


class _Replay(FakeBleakClient):
    """Bleak client backed by a FakeDevice, for the connect helpers."""

    def __init__(self) -> None:
        super().__init__(b"")
        self.device = FakeDevice()
        self.mtu_size = 255
        self.connected = False
        self.disconnect_error: Exception | None = None

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False
        if self.disconnect_error:
            raise self.disconnect_error

    async def write_gatt_char(self, uuid, data, response):
        await super().write_gatt_char(uuid, data, response)
        frame = b"".join(self.writes)
        if len(frame) >= HEADER_LEN:
            length = int.from_bytes(frame[4:6], "big") - 2
            if len(frame) >= HEADER_LEN + length:
                self.writes.clear()
                await self.device.write_frame(frame[HEADER_LEN:])
                reply = await self.device.read_frame()
                from kasa.ble.framing import pack_frame

                self._incoming.append(pack_frame(reply))


async def test_open_session_logs_in():
    client = _Replay()
    async with open_session(client) as session:
        assert (await session.get_device_info())["model"] == "L430C"


async def test_connect_wraps_errors_and_keeps_original(monkeypatch):
    client = _Replay()
    monkeypatch.setattr("bleak.BleakClient", lambda *a, **k: client)
    async with connect("AA:BB:CC:DD:EE:FF") as session:
        assert (await session.get_device_info())["model"] == "L430C"
    assert not client.connected

    client = _Replay()
    client.disconnect_error = BleakError("disconnect failed")
    monkeypatch.setattr("bleak.BleakClient", lambda *a, **k: client)
    with pytest.raises(RuntimeError, match="original"):
        async with connect("AA:BB:CC:DD:EE:FF"):
            raise RuntimeError("original")

    class Unreachable(_Replay):
        async def connect(self) -> None:
            raise BleakError("not found")

    monkeypatch.setattr("bleak.BleakClient", lambda *a, **k: Unreachable())
    with pytest.raises(_ConnectionError, match="not found"):
        async with connect("AA:BB:CC:DD:EE:FF"):
            pass
