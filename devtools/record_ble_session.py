"""Record a BLE onboarding session for use as a test fixture.

Logs in with a fixed SRP private value, so the app side of the transcript is
deterministic, and sends two read-only ``get_device_info`` requests. The frames
are written as JSON to stdout. The replies contain the device's MAC, IDs and
network; redact them before committing a recording.

Usage: python devtools/record_ble_session.py <ble address>
"""

import asyncio
import json
import sys

from bleak import BleakClient

from kasa.ble import BleakLink, BleSetupSession
from kasa.ble.gatt import _negotiated_mtu
from kasa.ble.srp import SrpClient

#: Fixed private value; only meaningful for this recording.
PRIVATE = int("5eed" * 16, 16)


class RecordingLink:
    """Pass frames through and keep a copy of each."""

    def __init__(self, link: BleakLink) -> None:
        self._link = link
        self.frames: list[dict[str, str]] = []

    async def write_frame(self, payload: bytes) -> None:
        """Record and send a frame."""
        self.frames.append({"app": payload.decode()})
        await self._link.write_frame(payload)

    async def read_frame(self) -> bytes:
        """Receive and record a frame."""
        payload = await self._link.read_frame()
        self.frames.append({"device": payload.decode()})
        return payload


async def main(address: str) -> None:
    """Record one session with the device at *address*."""
    async with BleakClient(address, timeout=30) as client:
        link = BleakLink(client, await _negotiated_mtu(client))
        await link.start()
        try:
            recorder = RecordingLink(link)
            session = BleSetupSession(recorder, srp=SrpClient(private=PRIVATE))
            await session.login()
            # Two requests, so the transcript covers a non-zero sequence number.
            await session.query("get_device_info")
            await session.query("get_device_info")
        finally:
            await link.stop()
    json.dump(
        {"private": hex(PRIVATE), "frames": recorder.frames}, sys.stdout, indent=1
    )


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
