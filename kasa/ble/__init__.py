"""Wi-Fi onboarding of unconfigured devices over Bluetooth LE.

Newer Tapo devices no longer open a setup access point; their first-time setup
happens over Bluetooth instead. This package implements the SRP based
onboarding protocol these devices use: read the device info, scan for networks
and hand over Wi-Fi credentials, without the Tapo app or a cloud account.
Bluetooth access needs the optional ``bleak`` dependency, installed with the
``ble`` extra of python-kasa.

Tested with the L430C bulb (firmware 1.0.9) on Windows. Other bulbs advertising
protocol version 1 or 2 should work; other product types are recognised but not
supported. Devices using the newer TPAP protocol (version 4) are not supported.

From the command line, list devices waiting for setup and connect one:

.. code-block:: shell

    kasa ble discover
    kasa ble --address 02:00:00:00:10:45 scan
    kasa ble --address 02:00:00:00:10:45 join MyNetwork

macOS hides Bluetooth addresses. There, pass the UUID that ``discover`` shows
instead; it is only valid on the same computer.

From code, :func:`connect` yields a logged-in :class:`BleSetupSession`:

.. code-block:: python

    async with connect("02:00:00:00:10:45") as session:
        networks = await session.wifi_scan()
        await session.wifi_join("MyNetwork", "password", "wpa2_psk")
        await session.wait_for_wifi()
        address = (await session.get_device_info())["ip"]

Integrations that manage their own Bluetooth connection, for example through a
proxy, pass a connected bleak client to :func:`open_session` instead.

Devices that are already set up and bound to a TP-Link account answer as well,
when given that account's login secret (the KLAP local authentication hash),
e.g. to restart a device whose Wi-Fi does not respond:

.. code-block:: python

    from kasa.ble.srp import auth_hash

    secret = auth_hash("user@example.com", "password")
    async with connect("02:00:00:00:20:D5", auth_hash=secret) as session:
        await session.reboot()

Whether a device needs setup is told by its advertisement:

>>> from kasa.ble import BleAdvertisement
>>> data = bytes.fromhex("010902000123456789abcdef010180")
>>> adv = BleAdvertisement.from_service_data(data)
>>> adv.uses_srp_login, adv.is_bound
(True, False)

A device serves one connection at a time. Measured on an L430C, a login that
starts right after the previous session ended is rejected once (the session
retries it); with 5 seconds in between, every login succeeded. Sessions cut off
right after the login did not upset the device.

The login reply carries a session ID (``si``), and the device accepts it on the
next connection to resume that session without the SRP exchange. This is not
used: connecting takes most of the time, so resuming saves little, and it would
require storing each device's session key.

.. note::

    The login uses a password built into the Tapo app, so it does not prove
    the identity of the device. Anything nearby that answers as the device will
    receive the Wi-Fi password sent with :meth:`BleSetupSession.wifi_join`.
"""

from .advertisement import (
    SERVICE_UUID,
    BleAdvertisement,
    BleProductType,
    BleProtocolVersion,
)
from .gatt import BleakLink, connect, open_session
from .session import (
    BleHandshakeErrorCode,
    BleLink,
    BleSetupSession,
    WifiConnectionStatus,
    WifiJoinTimeoutError,
)

__all__ = [
    "SERVICE_UUID",
    "BleAdvertisement",
    "BleHandshakeErrorCode",
    "BleLink",
    "BleProductType",
    "BleProtocolVersion",
    "BleSetupSession",
    "BleakLink",
    "WifiConnectionStatus",
    "WifiJoinTimeoutError",
    "connect",
    "open_session",
]
