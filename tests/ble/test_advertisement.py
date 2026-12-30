import pytest

from kasa.ble import BleAdvertisement, BleProductType, BleProtocolVersion

# Service data seen from an L430C (fw 1.0.9).
UNCONFIGURED = bytes.fromhex("010902000123456789abcdef010180")
ON_WIFI = bytes.fromhex("010102000123456789abcdef010180")
APP_PAIRED = bytes.fromhex("01020200fedcba9876543210010180")


def test_unconfigured_bulb():
    adv = BleAdvertisement.from_service_data(UNCONFIGURED)
    assert adv.protocol_version == BleProtocolVersion.BCCP
    assert adv.product_type == BleProductType.BULB
    assert adv.device_id_hash == "0123456789abcdef"
    assert adv.uses_srp_login
    assert not adv.is_bound
    assert adv.needs_wifi


def test_bulb_after_wifi_join():
    adv = BleAdvertisement.from_service_data(ON_WIFI)
    assert not adv.needs_wifi
    assert not adv.is_bound


def test_bulb_paired_with_app():
    adv = BleAdvertisement.from_service_data(APP_PAIRED)
    assert adv.is_bound
    assert not adv.needs_wifi


def test_tpap_has_extra_byte():
    """Regression: TPAP fields were read one byte early."""
    # version 4, tpap_info 0x55, status 0x02 (bound), product 3 (plug)
    adv = BleAdvertisement.from_service_data(
        bytes.fromhex("0455020300") + bytes(range(8))
    )
    assert adv.tpap_info == 0x55
    assert adv.status == 0x02
    assert adv.is_bound
    assert adv.product_type == BleProductType.PLUG_AND_SWITCH
    assert adv.device_id_hash == "0001020304050607"
    assert not adv.uses_srp_login


@pytest.mark.parametrize(
    ("data", "status", "product"),
    [
        (b"", 0x01, BleProductType.UNDEFINED),
        (b"\x01", 0x01, BleProductType.UNDEFINED),
        (b"\x01\x09", 0x09, BleProductType.UNDEFINED),
        (b"\x01\x09\x02\x00\x01", 0x09, BleProductType.BULB),
    ],
)
def test_short_data_uses_app_defaults(data, status, product):
    """Regression: one short advertisement aborted the whole discovery."""
    adv = BleAdvertisement.from_service_data(data)
    assert adv.status == status
    assert adv.product_type == product
    assert adv.device_id_hash == ""


def test_non_bulb_not_claimed_supported():
    plug = bytearray(UNCONFIGURED)
    plug[2] = BleProductType.PLUG_AND_SWITCH
    assert not BleAdvertisement.from_service_data(bytes(plug)).uses_srp_login
