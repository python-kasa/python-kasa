"""Parsing of the BLE advertisement sent by unconfigured Tapo devices."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

#: Service data UUID carrying the onboarding advertisement.
SERVICE_UUID = "00008641-0000-1000-8000-00805f9b34fb"

_BOUND_FLAG = 0x02
_NO_WIFI_FLAG = 0x08
_DEFAULT_STATUS = 0x01
_ID_HASH_LEN = 8


class BleProtocolVersion(IntEnum):
    """Onboarding protocol announced in the advertisement."""

    BCCP = 1
    SRP = 2
    MESH = 3
    TPAP = 4


class BleProductType(IntEnum):
    """Product type announced in the advertisement."""

    UNDEFINED = 0
    LOCK = 1
    BULB = 2
    PLUG_AND_SWITCH = 3
    HUB = 4
    ROBOT = 5
    LOCK_KEYPAD = 9
    THERMOSTAT = 10


@dataclass(frozen=True)
class BleAdvertisement:
    """Decoded onboarding advertisement."""

    protocol_version: int
    status: int
    product_type: int
    device_id_hash: str
    #: Only present for TPAP devices.
    tpap_info: int = 0

    @property
    def is_bound(self) -> bool:
        """Return True if the device is already bound to a cloud account."""
        return bool(self.status & _BOUND_FLAG)

    @property
    def needs_wifi(self) -> bool:
        """Return True if the device has no Wi-Fi network configured yet.

        Unverified: observed on an L430C, where this flag is cleared once the
        device has joined a network. The Tapo app does not use it.
        """
        return bool(self.status & _NO_WIFI_FLAG)

    @property
    def uses_srp_login(self) -> bool:
        """Return True if the device uses the SRP login implemented here.

        The Tapo app onboards bulbs advertising version 1 or 2 with this login.
        Other product types with these versions use flows that were not traced.
        """
        return self.product_type == BleProductType.BULB and self.protocol_version in (
            BleProtocolVersion.BCCP,
            BleProtocolVersion.SRP,
        )

    @classmethod
    def from_service_data(cls, data: bytes) -> BleAdvertisement:
        """Parse the service data published under :data:`SERVICE_UUID`.

        Mirrors the Tapo app: missing trailing fields fall back to defaults
        rather than failing, and TPAP devices carry an extra byte after the
        protocol version.
        """
        fields = iter(data)
        protocol_version = next(fields, 0)
        tpap_info = (
            next(fields, 0) if protocol_version == BleProtocolVersion.TPAP else 0
        )
        status = next(fields, _DEFAULT_STATUS)
        product_type = next(fields, BleProductType.UNDEFINED)
        next(fields, None)  # reserved
        id_hash = bytes(fields)[:_ID_HASH_LEN]
        return cls(
            protocol_version=protocol_version,
            status=status,
            product_type=product_type,
            device_id_hash=id_hash.hex() if len(id_hash) == _ID_HASH_LEN else "",
            tpap_info=tpap_info,
        )
