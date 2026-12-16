import base64
from unittest.mock import AsyncMock, MagicMock

import pytest

from kasa.device import WifiNetwork
from kasa.exceptions import DeviceError, SmartErrorCode
from kasa.smart import SmartDevice


def _ap(ssid: str, **extra) -> dict:
    return {"ssid": base64.b64encode(ssid.encode()).decode(), **extra}


def _device(*pages: dict) -> tuple[SmartDevice, AsyncMock]:
    query = AsyncMock(side_effect=[{"get_wireless_scan_info": page} for page in pages])
    protocol = MagicMock()
    protocol.query = query
    return SmartDevice("127.0.0.1", protocol=protocol), query


async def test_scan_refreshes_and_pages():
    """Regression: a configured bulb returned an empty list without refresh."""
    dev, query = _device(
        {"ap_list": [_ap("A", key_type="wpa2_psk", signal_level=3)], "sum": 2},
        {"ap_list": [_ap("B", key_type="none", signal_level=1)], "sum": 2},
    )
    networks = await dev.wifi_scan()
    assert networks == [
        WifiNetwork(ssid="A", key_type="wpa2_psk", signal_level=3),
        WifiNetwork(ssid="B", key_type="none", signal_level=1),
    ]
    assert [call.args[0] for call in query.await_args_list] == [
        {"get_wireless_scan_info": {"start_index": 0, "refresh": 1}},
        {"get_wireless_scan_info": {"start_index": 1}},
    ]


async def test_scan_bulb_fields_only():
    """Regression: bulbs omit cipher_type, channel and bssid, which raised KeyError."""
    dev, _ = _device({"ap_list": [_ap("A", key_type="wpa2_psk", signal_level=2)]})
    assert await dev.wifi_scan() == [
        WifiNetwork(ssid="A", key_type="wpa2_psk", signal_level=2)
    ]


async def test_scan_full_fields():
    dev, _ = _device(
        {
            "ap_list": [
                _ap(
                    "A",
                    key_type="wpa2_psk",
                    signal_level=2,
                    cipher_type=2,
                    channel=6,
                    bssid="aa:bb",
                )
            ],
            "sum": 1,
        }
    )
    (network,) = await dev.wifi_scan()
    assert (network.cipher_type, network.channel, network.bssid) == (2, 6, "aa:bb")


async def test_scan_without_refresh_if_rejected():
    """Firmware rejecting the refresh parameter is asked again without it."""
    rejected = DeviceError("bad params", error_code=SmartErrorCode.PARAMS_ERROR)
    query = AsyncMock(
        side_effect=[rejected, {"get_wireless_scan_info": {"ap_list": [_ap("A")]}}]
    )
    protocol = MagicMock()
    protocol.query = query
    dev = SmartDevice("127.0.0.1", protocol=protocol)
    assert [n.ssid for n in await dev.wifi_scan()] == ["A"]
    assert query.await_args_list[1].args[0] == {
        "get_wireless_scan_info": {"start_index": 0}
    }


async def test_scan_error_without_refresh_is_raised():
    """A device failing the plain request too reports that error."""
    query = AsyncMock(
        side_effect=DeviceError("x", error_code=SmartErrorCode.UNSPECIFIC_ERROR)
    )
    protocol = MagicMock()
    protocol.query = query
    with pytest.raises(DeviceError):
        await SmartDevice("127.0.0.1", protocol=protocol).wifi_scan()
    assert query.await_count == 2
    assert query.await_args_list[1].args[0] == {
        "get_wireless_scan_info": {"start_index": 0}
    }


async def test_scan_error_on_later_page_is_raised():
    """Only the first, refreshing request is retried; later page errors propagate."""
    query = AsyncMock(
        side_effect=[
            {"get_wireless_scan_info": {"ap_list": [_ap("A")], "sum": 2}},
            DeviceError("x", error_code=SmartErrorCode.UNSPECIFIC_ERROR),
        ]
    )
    protocol = MagicMock()
    protocol.query = query
    with pytest.raises(DeviceError):
        await SmartDevice("127.0.0.1", protocol=protocol).wifi_scan()
    assert query.await_count == 2


async def test_scan_stops_at_page_limit():
    """A device that keeps reporting more networks than it returns is cut off."""
    page = {"ap_list": [_ap("A")], "sum": 1000}
    dev, query = _device(*[page] * SmartDevice._MAX_SCAN_PAGES)
    networks = await dev.wifi_scan()
    assert len(networks) == SmartDevice._MAX_SCAN_PAGES
    assert query.await_count == SmartDevice._MAX_SCAN_PAGES


async def test_scan_empty():
    dev, query = _device({"ap_list": [], "wep_supported": False})
    assert await dev.wifi_scan() == []
    assert query.await_count == 1
