"""GATT link to the onboarding service, using bleak."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING

from ..exceptions import KasaException, _ConnectionError
from .framing import HEADER_LEN, pack_frame, payload_length, verify_frame
from .session import BleSetupSession

if TYPE_CHECKING:
    from bleak import BleakClient
    from bleak.backends.device import BLEDevice

_LOGGER = logging.getLogger(__name__)

READ_CHAR_UUID = "00008882-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID = "00008883-0000-1000-8000-00805f9b34fb"

_MAX_MTU = 255
_MTU_OVERHEAD = 5
_DEFAULT_MTU = 23
#: The service has no notify characteristic, so replies must be polled.
_POLL_INTERVAL = 0.05
#: Receive buffer limit; the Tapo app uses the same.
_MAX_BUFFER = 1 << 20

INSTALL_HINT = "BLE onboarding needs bleak, install the ble extra of python-kasa"


def _bleak_error() -> type[Exception]:
    try:
        from bleak.exc import BleakError
    except ImportError as ex:
        raise KasaException(INSTALL_HINT) from ex
    return BleakError


async def _negotiated_mtu(client: BleakClient) -> int:
    # BlueZ only reports the real MTU after it was acquired explicitly; bleak
    # has no public API for that yet, so use the backend method when present.
    acquire = getattr(getattr(client, "_backend", None), "_acquire_mtu", None)
    if acquire is not None:
        try:
            await acquire()
        except Exception:  # noqa: BLE001 - fall back to the default MTU below
            _LOGGER.debug("Could not acquire the BLE MTU, using the default")
    try:
        return min(client.mtu_size or _DEFAULT_MTU, _MAX_MTU)
    except Exception:  # noqa: BLE001 - some backends raise before acquisition
        return _DEFAULT_MTU


class BleakLink:
    """Frame link over the onboarding GATT service.

    The device exposes a write characteristic and a read characteristic with
    no notifications, so incoming bytes are collected by a polling task. Like
    the Tapo app, reads pause while a frame is being written.
    """

    def __init__(self, client: BleakClient, mtu: int = _DEFAULT_MTU) -> None:
        self._client = client
        self._chunk = mtu - _MTU_OVERHEAD
        self._buffer = bytearray()
        self._data = asyncio.Condition()
        self._io = asyncio.Lock()
        self._poller: asyncio.Task[None] | None = None
        self._bleak_error = _bleak_error()
        #: Set once the byte stream can no longer be trusted.
        self._broken: str | None = None
        self._wakeup: asyncio.Task[None] | None = None

    def _check_usable(self) -> None:
        if self._broken is not None:
            raise _ConnectionError(f"BLE link is unusable: {self._broken}")

    async def start(self) -> None:
        """Start collecting incoming bytes."""
        self._poller = asyncio.create_task(self._poll())
        self._poller.add_done_callback(self._on_poller_done)

    def _on_poller_done(self, _task: asyncio.Task[None]) -> None:
        # Wake readers only once the poller counts as done; waking them from
        # inside the poller let a reader see it still running and wait forever.
        self._wakeup = asyncio.get_running_loop().create_task(self._notify())

    async def _notify(self) -> None:
        async with self._data:
            self._data.notify_all()

    async def stop(self) -> None:
        """Stop collecting incoming bytes."""
        poller, self._poller = self._poller, None
        if poller is None:
            return
        poller.cancel()
        # A read error was already reported to the reader through read_frame,
        # so collect the poller's outcome instead of raising it again.
        await asyncio.gather(poller, return_exceptions=True)

    async def _poll(self) -> None:
        while True:
            async with self._io:
                data = await self._client.read_gatt_char(READ_CHAR_UUID)
            if not data:
                await asyncio.sleep(_POLL_INTERVAL)
                continue
            async with self._data:
                self._buffer += data
                self._data.notify_all()
            if len(self._buffer) > _MAX_BUFFER:
                self._broken = "the device sent more data than expected"
                raise _ConnectionError(self._broken)

    async def write_frame(self, payload: bytes) -> None:
        """Send one frame, split to the negotiated MTU."""
        self._check_usable()
        frame = pack_frame(payload)
        completed = False
        try:
            async with self._io:
                for offset in range(0, len(frame), self._chunk):
                    await self._client.write_gatt_char(
                        WRITE_CHAR_UUID,
                        frame[offset : offset + self._chunk],
                        response=True,
                    )
            completed = True
        except (self._bleak_error, OSError) as ex:
            # Some backends, e.g. WinRT, report a dropped device as OSError.
            raise _ConnectionError(f"Writing to the device failed: {ex}") from ex
        finally:
            if not completed:
                # Part of the frame may have reached the device; the next frame
                # would be appended to it.
                self._broken = "a frame was only partly written"

    def _complete_frame_size(self) -> int | None:
        if len(self._buffer) < HEADER_LEN:
            return None
        try:
            size = HEADER_LEN + payload_length(bytes(self._buffer[:HEADER_LEN]))
        except KasaException as ex:
            self._broken = str(ex)
            raise _ConnectionError(self._broken) from ex
        return size if len(self._buffer) >= size else None

    async def read_frame(self) -> bytes:
        """Return the payload of the next complete frame.

        Nothing is taken from the buffer until the whole frame has arrived, so
        a cancelled read leaves the stream intact.
        """
        self._check_usable()
        async with self._data:
            while (size := self._complete_frame_size()) is None:
                self._check_usable()
                poller = self._poller
                if poller is None:
                    raise KasaException("BLE link is not started")
                if poller.done():
                    cause = None if poller.cancelled() else poller.exception()
                    raise _ConnectionError("BLE link stopped receiving data") from cause
                await self._data.wait()
            frame = bytes(self._buffer[:size])
            del self._buffer[:size]
        try:
            verify_frame(frame[:HEADER_LEN], frame[HEADER_LEN:])
        except KasaException as ex:
            # The frame was cut using its unverified length, so the stream may
            # now be misaligned; later frames cannot be trusted.
            self._broken = str(ex)
            raise
        return frame[HEADER_LEN:]


@asynccontextmanager
async def open_session(
    client: BleakClient, *, auth_hash: bytes | None = None
) -> AsyncIterator[BleSetupSession]:
    """Yield a logged-in session on an already connected *client*.

    Use this when the connection is managed elsewhere, e.g. by an integration
    that connects through a Bluetooth proxy. *auth_hash* logs in to a device
    bound to a TP-Link account, see :class:`BleSetupSession`.
    """
    link = BleakLink(client, await _negotiated_mtu(client))
    await link.start()
    try:
        session = BleSetupSession(link, auth_hash=auth_hash)
        await session.login()
        yield session
    finally:
        await link.stop()


@asynccontextmanager
async def connect(
    device: BLEDevice | str,
    *,
    timeout: float = 20.0,
    auth_hash: bytes | None = None,
) -> AsyncIterator[BleSetupSession]:
    """Connect to a device over Bluetooth and yield a logged-in session.

    *device* is a ``BLEDevice`` from a scan or a BLE address. Devices bound to
    a TP-Link account need *auth_hash*, see :class:`BleSetupSession`.
    """
    bleak_error = _bleak_error()
    from bleak import BleakClient

    try:
        client = BleakClient(device, timeout=timeout)
        await client.connect()
    except (bleak_error, TimeoutError) as ex:
        raise _ConnectionError(f"Could not connect to {device}: {ex}") from ex
    try:
        async with open_session(client, auth_hash=auth_hash) as session:
            yield session
    finally:
        # A failed disconnect must not hide the error that ended the session.
        with suppress(bleak_error, TimeoutError):
            await client.disconnect()
