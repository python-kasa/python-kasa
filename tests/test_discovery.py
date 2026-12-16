# type: ignore
# ruff: noqa: S106

import asyncio
import base64
import json
import logging
import re
import socket
from asyncio import timeout as asyncio_timeout
from collections import Counter
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest  # type: ignore # https://github.com/pytest-dev/pytest/issues/3342
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding as asymmetric_padding
from pytest_mock import MockerFixture

from kasa import (
    Credentials,
    Device,
    DeviceType,
    Discover,
    IotProtocol,
    KasaException,
    device_factory,
)
from kasa.device_factory import (
    get_device_class_from_family,
    get_device_class_from_sys_info,
    get_protocol,
)
from kasa.deviceconfig import (
    DeviceConfig,
    DeviceConnectionParameters,
    DeviceEncryptionType,
    DeviceFamily,
    TpapParameters,
)
from kasa.discover import (
    ConnectAttempt,
    DiscoveryResult,
    _AesDiscoveryQuery,
    _DiscoverProtocol,
    json_dumps,
)
from kasa.exceptions import (
    AuthenticationError,
    DeviceError,
    SmartErrorCode,
    UnsupportedDeviceError,
    UnsupportedEncryptionError,
)
from kasa.iot import IotDevice, IotPlug
from kasa.protocols import BaseProtocol, SmartCamProtocol, SmartProtocol
from kasa.smart import SmartDevice
from kasa.smartcam import SmartCamDevice
from kasa.transports import KlapTransportV2
from kasa.transports.aestransport import AesEncyptionSession
from kasa.transports.tpaptransport import (
    TpapCameraTransport,
    TpapKasaTransport,
    TpapTransport,
    TpapVacuumTransport,
)
from kasa.transports.xortransport import XorEncryption, XorTransport

from .conftest import (
    bulb_iot,
    dimmer_iot,
    lightstrip_iot,
    load_fixture,
    new_discovery,
    plug_iot,
    strip_iot,
    wallswitch_iot,
)
from .transports.test_tpaptransport import CREDENTIALS, DUMMY_QUERY, MockTpapDevice

# A physical device has to respond to discovery for the tests to work.
pytestmark = [pytest.mark.requires_dummy]

UNSUPPORTED = {
    "result": {
        "device_id": "xx",
        "owner": "xx",
        "device_type": "SMART.TAPOXMASTREE",
        "device_model": "P110(EU)",
        "ip": "127.0.0.1",
        "mac": "48-22xxx",
        "is_support_iot_cloud": True,
        "obd_src": "tplink",
        "factory_default": False,
        "mgt_encrypt_schm": {
            "is_support_https": False,
            "encrypt_type": "AES",
            "http_port": 80,
            "lv": 2,
        },
    },
    "error_code": 0,
}


@wallswitch_iot
async def test_type_detection_switch(dev: Device) -> None:
    d = Discover._get_device_class(dev._last_update)("localhost")
    with pytest.deprecated_call(match="use device_type property instead"):
        assert d.is_wallswitch
    assert d.device_type is DeviceType.WallSwitch


@plug_iot
async def test_type_detection_plug(dev: Device) -> None:
    d = Discover._get_device_class(dev._last_update)("localhost")
    assert d.device_type == DeviceType.Plug


@bulb_iot
async def test_type_detection_bulb(dev: Device) -> None:
    d = Discover._get_device_class(dev._last_update)("localhost")
    # TODO: light_strip is a special case for now to force bulb tests on it

    if d.device_type is not DeviceType.LightStrip:
        assert d.device_type == DeviceType.Bulb


@strip_iot
async def test_type_detection_strip(dev: Device) -> None:
    d = Discover._get_device_class(dev._last_update)("localhost")
    assert d.device_type == DeviceType.Strip


@dimmer_iot
async def test_type_detection_dimmer(dev: Device) -> None:
    d = Discover._get_device_class(dev._last_update)("localhost")
    assert d.device_type == DeviceType.Dimmer


@lightstrip_iot
async def test_type_detection_lightstrip(dev: Device) -> None:
    d = Discover._get_device_class(dev._last_update)("localhost")
    assert d.device_type == DeviceType.LightStrip


@pytest.mark.xdist_group(name="caplog")
async def test_type_unknown(caplog: pytest.LogCaptureFixture) -> None:
    invalid_info = {"system": {"get_sysinfo": {"type": "nosuchtype"}}}
    assert Discover._get_device_class(invalid_info) is IotPlug
    msg = "Unknown device type nosuchtype, falling back to plug"
    assert msg in caplog.text


@pytest.mark.parametrize("custom_port", [123, None])
async def test_discover_single(
    discovery_mock, custom_port: int | None, mocker: MockerFixture
) -> None:
    """Make sure that discover_single returns an initialized SmartDevice instance."""
    host = "127.0.0.1"
    discovery_mock.ip = host
    discovery_mock.port_override = custom_port

    disco_data = discovery_mock.discovery_data
    device_class = Discover._get_device_class(disco_data)
    http_port = (
        DiscoveryResult.from_dict(disco_data["result"]).mgt_encrypt_schm.http_port
        if "result" in disco_data
        else None
    )

    # discovery_mock patches protocol query methods so use spy here.
    update_mock = mocker.spy(device_class, "update")

    x = await Discover.discover_single(
        host, port=custom_port, credentials=Credentials()
    )
    assert issubclass(x.__class__, Device)
    assert x._discovery_info is not None
    assert (
        x.port == custom_port
        or x.port == discovery_mock.default_port
        or x.port == http_port
    )
    # Make sure discovery does not call update()
    assert update_mock.call_count == 0
    if discovery_mock.default_port != 9999:
        assert x.alias is None

    ct = DeviceConnectionParameters.from_values(
        discovery_mock.device_type,
        discovery_mock.encrypt_type,
        login_version=discovery_mock.login_version,
        https=discovery_mock.https,
        http_port=discovery_mock.http_port,
        tpap=discovery_mock.tpap,
    )
    config = DeviceConfig(
        host=host,
        port_override=custom_port,
        connection_type=ct,
        credentials=Credentials(),
    )
    assert x.config == config


async def test_discover_single_hostname(discovery_mock, mocker: MockerFixture) -> None:
    """Make sure that discover_single returns an initialized SmartDevice instance."""
    host = "foobar"
    ip = "127.0.0.1"

    discovery_mock.ip = ip
    device_class = Discover._get_device_class(discovery_mock.discovery_data)
    update_mock = mocker.patch.object(device_class, "update")

    x = await Discover.discover_single(host, credentials=Credentials())
    assert issubclass(x.__class__, Device)
    assert x._discovery_info is not None
    assert x.host == host
    assert update_mock.call_count == 0

    mocker.patch("socket.getaddrinfo", side_effect=socket.gaierror())
    with pytest.raises(KasaException):
        x = await Discover.discover_single(host, credentials=Credentials())


async def test_discover_credentials(mocker: MockerFixture) -> None:
    """Make sure that discover gives credentials precedence over un and pw."""
    host = "127.0.0.1"

    async def mock_discover(self, *_, **__):
        self.discovered_devices = {host: MagicMock()}
        self.seen_hosts.add(host)
        self._handle_discovered_event()

    mocker.patch.object(_DiscoverProtocol, "do_discover", new=mock_discover)
    dp = mocker.spy(_DiscoverProtocol, "__init__")

    # Only credentials passed
    await Discover.discover(credentials=Credentials(), timeout=0)
    assert dp.mock_calls[0].kwargs["credentials"] == Credentials()
    # Credentials and un/pw passed
    await Discover.discover(
        credentials=Credentials(), username="Foo", password="Bar", timeout=0
    )
    assert dp.mock_calls[1].kwargs["credentials"] == Credentials()
    # Only un/pw passed
    await Discover.discover(username="Foo", password="Bar", timeout=0)
    assert dp.mock_calls[2].kwargs["credentials"] == Credentials("Foo", "Bar")
    # Only un passed, credentials should be None
    await Discover.discover(username="Foo", timeout=0)
    assert dp.mock_calls[3].kwargs["credentials"] is None


async def test_discover_single_credentials(mocker: MockerFixture) -> None:
    """Make sure that discover_single gives credentials precedence over un and pw."""
    host = "127.0.0.1"

    async def mock_discover(self, *_, **__):
        self.discovered_devices = {host: MagicMock()}
        self.seen_hosts.add(host)
        self._handle_discovered_event()

    mocker.patch.object(_DiscoverProtocol, "do_discover", new=mock_discover)
    dp = mocker.spy(_DiscoverProtocol, "__init__")

    # Only credentials passed
    await Discover.discover_single(host, credentials=Credentials(), timeout=0)
    assert dp.mock_calls[0].kwargs["credentials"] == Credentials()
    # Credentials and un/pw passed
    await Discover.discover_single(
        host, credentials=Credentials(), username="Foo", password="Bar", timeout=0
    )
    assert dp.mock_calls[1].kwargs["credentials"] == Credentials()
    # Only un/pw passed
    await Discover.discover_single(host, username="Foo", password="Bar", timeout=0)
    assert dp.mock_calls[2].kwargs["credentials"] == Credentials("Foo", "Bar")
    # Only un passed, credentials should be None
    await Discover.discover_single(host, username="Foo", timeout=0)
    assert dp.mock_calls[3].kwargs["credentials"] is None


async def test_discover_single_unsupported(
    unsupported_device_info: dict, mocker: MockerFixture
) -> None:
    """Make sure that discover_single handles unsupported devices correctly."""
    host = "127.0.0.1"

    # Test with a valid unsupported response
    with pytest.raises(
        UnsupportedDeviceError,
    ):
        await Discover.discover_single(host)


def _p115_reply(*, tpap: dict | None, encrypt_type: str, preferred: bool) -> dict:
    """P115(EU) fw 1.4.8 reply as posted on #1592, identifiers masked."""
    result = {
        **UNSUPPORTED["result"],
        "device_type": "SMART.TAPOPLUG",
        "device_model": "P115(EU)",
        "mac": "60-15-6F-00-00-00",
        "tpap_preferred": preferred,
        "protocol_version": 1,
        "mgt_encrypt_schm": {
            "is_support_https": False,
            "http_port": 80,
            "encrypt_type": encrypt_type,
            "lv": 2,
        },
    }
    if tpap is not None:
        result["tpap"] = tpap
    return {"result": result, "error_code": 0}


async def test_discover_tpap_object_routes_to_tpap() -> None:
    """The tpap object gives TPAP (P115 fw 1.4.8, compatibility switch off)."""
    info = _p115_reply(
        tpap={"tls": 0, "dac": 0, "noc": 0, "pake": [2], "port": 80},
        encrypt_type="TPAP",
        preferred=True,
    )
    dev = Discover._get_device_instance(info, DeviceConfig("127.0.0.1"))

    assert isinstance(dev, SmartDevice)
    assert type(dev.protocol._transport) is TpapTransport
    assert dev.config.connection_type == DeviceConnectionParameters(
        device_family=DeviceFamily.SmartTapoPlug,
        encryption_type=DeviceEncryptionType.Tpap,
        login_version=2,
        https=False,
        http_port=80,
        tpap=TpapParameters(
            tls=0, port=80, pake=[2], mac="60-15-6F-00-00-00", owner="xx"
        ),
    )
    await dev.disconnect()


async def test_discover_without_tpap_object_ignores_tpap_preferred() -> None:
    """With the compatibility switch on, the P115 announces KLAP and no object."""
    info = _p115_reply(tpap=None, encrypt_type="KLAP", preferred=False)
    dev = Discover._get_device_instance(info, DeviceConfig("127.0.0.1"))

    assert dev.config.connection_type.encryption_type is DeviceEncryptionType.Klap
    assert isinstance(dev.protocol._transport, KlapTransportV2)
    await dev.disconnect()


async def test_discover_tpap_without_tpap_object_stays_on_tpap() -> None:
    """encrypt_type TPAP alone keeps TPAP."""
    info = _p115_reply(tpap=None, encrypt_type="TPAP", preferred=True)
    dev = Discover._get_device_instance(info, DeviceConfig("127.0.0.1"))

    assert dev.config.connection_type.encryption_type is DeviceEncryptionType.Tpap
    assert type(dev.protocol._transport) is TpapTransport
    await dev.disconnect()


def _c510w_reply() -> dict:
    """C510W hw 2.0 fw 1.3.4 reply as posted on #1592, identifiers masked."""
    return {
        "result": {
            "device_id": "REDACTED",
            "device_name": "#MASKED_NAME#",
            "device_type": "SMART.IPCAMERA",
            "device_model": "C510W",
            "ip": "127.0.0.1",
            "mac": "00-00-00-00-00-00",
            "hardware_version": "2.0",
            "firmware_version": "1.3.4 Build 260523 Rel.33481n",
            "factory_default": False,
            "is_support_iot_cloud": True,
            "isResetWiFi": False,
            "encrypt_type": ["4"],
            "tpap": {"pake": [2], "tls": 1, "noc": 1, "port": 443},
            "mgt_encrypt_schm": {"is_support_https": True},
            "protocol_version": 1,
            "sv": 1,
            "encrypt_info": {"sym_schm": "AES", "key": "", "data": ""},
        },
        "error_code": 0,
    }


def _c101_reply() -> dict:
    fixture = json.loads(load_fixture("smartcam", "C101(US)_5.0_1.4.3.json"))
    return {"result": fixture["discovery_result"]["result"], "error_code": 0}


@pytest.mark.parametrize(
    "info",
    [
        pytest.param(_c101_reply(), id="C101-fw-1.4.3"),
        pytest.param(_c510w_reply(), id="C510W-fw-1.3.4"),
    ],
)
async def test_discover_camera_with_tpap_object_ignores_aes(info: dict) -> None:
    """Cameras advertise AES next to the tpap object; the tpap object wins."""
    dev = Discover._get_device_instance(info, DeviceConfig("127.0.0.1"))

    assert isinstance(dev, SmartCamDevice)
    assert isinstance(dev.protocol, SmartCamProtocol)
    assert type(dev.protocol._transport) is TpapCameraTransport
    ctype = dev.config.connection_type
    assert ctype.encryption_type is DeviceEncryptionType.Tpap
    assert ctype.https is True
    assert ctype.tpap == TpapParameters(
        tls=1, port=443, pake=[2], mac=info["result"]["mac"]
    )
    await dev.disconnect()


async def test_discover_iot_device_with_tpap() -> None:
    """KL420L5 fw 1.4.2 announces TPAP and gets the IOT protocol over TPAP."""
    info = {
        "result": {
            **UNSUPPORTED["result"],
            "device_type": "IOT.SMARTBULB",
            "device_model": "KL420L5(US)",
            "tpap_preferred": True,
            "tpap": {"tls": 0, "dac": 1, "noc": 1, "pake": [2], "port": 80},
            "mgt_encrypt_schm": {
                "is_support_https": False,
                "encrypt_type": "TPAP",
                "http_port": 80,
                "lv": 2,
            },
        },
        "error_code": 0,
    }
    dev = Discover._get_device_instance(info, DeviceConfig("127.0.0.1"))
    # Discovery only has the family; connect() picks the class from sysinfo
    assert isinstance(dev, IotDevice)
    assert isinstance(dev.protocol, IotProtocol)
    assert type(dev.protocol._transport) is TpapKasaTransport
    assert dev.config.connection_type.tpap == TpapParameters(
        tls=0, port=80, pake=[2], dac=True, mac="48-22xxx", owner="xx"
    )
    await dev.disconnect()


async def test_discover_tpap_object_with_unexpected_values() -> None:
    """Values of the wrong type fall back to defaults, the device stays usable."""
    info = _p115_reply(
        tpap={"tls": "x", "port": [80], "pake": 2, "user_hash_type": None, "dac": 2},
        encrypt_type="TPAP",
        preferred=True,
    )
    dev = Discover._get_device_instance(info, DeviceConfig("127.0.0.1"))

    assert dev.config.connection_type.tpap == TpapParameters(
        mac="60-15-6F-00-00-00", owner="xx"
    )
    await dev.disconnect()


@pytest.mark.parametrize(
    "tpap",
    [
        pytest.param([2], id="list"),
        pytest.param("TPAP", id="string"),
        pytest.param(True, id="true"),
    ],
)
async def test_discover_tpap_that_is_not_an_object_is_unsupported(
    mocker: MockerFixture, tpap: object
) -> None:
    """A tpap value that isn't an object can't be read, so the device is unsupported."""
    info = _p115_reply(tpap=None, encrypt_type="TPAP", preferred=True)
    info["result"]["tpap"] = tpap
    mocker.patch("kasa.discover.json_loads", return_value=info)
    on_unsupported = AsyncMock()
    proto = _DiscoverProtocol(on_unsupported=on_unsupported)

    proto.datagram_received(b"", ("127.0.0.1", Discover.DISCOVERY_PORT_2))
    await asyncio.gather(*proto.callback_tasks)

    assert not proto.discovered_devices
    error = proto.unsupported_device_exceptions["127.0.0.1"]
    assert "Unable to parse discovery from device" in str(error)
    on_unsupported.assert_awaited_once_with(error)


async def test_discover_stored_tpap_config_round_trips() -> None:
    """HA stores the config and reconnects from it without rediscovering."""
    info = _p115_reply(
        tpap={"tls": 0, "dac": 1, "noc": 1, "pake": [2], "port": 80},
        encrypt_type="TPAP",
        preferred=True,
    )
    dev = Discover._get_device_instance(info, DeviceConfig("127.0.0.1"))
    stored = dev.config.to_dict()

    assert stored["connection_type"]["tpap"] == {
        "tls": 0,
        "port": 80,
        "pake": [2],
        "dac": True,
        "mac": "60-15-6F-00-00-00",
        "owner": "xx",
    }
    assert DeviceConfig.from_dict(stored) == dev.config
    # Home Assistant stores the config with the credentials hash only
    ha_stored = dev.config.to_dict_control_credentials(credentials_hash="hash")
    assert ha_stored["connection_type"]["tpap"] == stored["connection_type"]["tpap"]
    assert DeviceConfig.from_dict(ha_stored).connection_type == (
        dev.config.connection_type
    )
    # Configs stored before the tpap field still load
    del stored["connection_type"]["tpap"]
    assert DeviceConfig.from_dict(stored).connection_type.tpap is None
    await dev.disconnect()


async def test_discover_single_no_response(mocker: MockerFixture) -> None:
    """Make sure that discover_single handles no response correctly."""
    host = "127.0.0.1"
    mocker.patch.object(_DiscoverProtocol, "do_discover")
    with pytest.raises(
        KasaException, match=f"Timed out getting discovery response for {host}"
    ):
        await Discover.discover_single(host, discovery_timeout=0)


INVALIDS = [
    ("No 'system' or 'get_sysinfo' in response", {"no": "data"}),
    (
        "Unable to find the device type field",
        {"system": {"get_sysinfo": {"missing_type": 1}}},
    ),
]


@pytest.mark.parametrize(("msg", "data"), INVALIDS)
async def test_discover_invalid_info(
    msg: str, data: dict, mocker: MockerFixture
) -> None:
    """Make sure that invalid discovery information raises an exception."""
    host = "127.0.0.1"

    async def mock_discover(self):
        self.datagram_received(
            XorEncryption.encrypt(json_dumps(data))[4:], (host, 9999)
        )

    mocker.patch.object(_DiscoverProtocol, "do_discover", mock_discover)

    with pytest.raises(KasaException, match=msg):
        await Discover.discover_single(host)


async def test_discover_send(mocker: MockerFixture) -> None:
    """Test discovery parameters."""
    discovery_timeout = 0
    discovery_ports = 3
    proto = _DiscoverProtocol(discovery_timeout=discovery_timeout)
    assert proto.discovery_packets == 3
    assert proto.target_1 == ("255.255.255.255", 9999)
    transport = mocker.patch.object(proto, "transport")
    await proto.do_discover()
    assert transport.sendto.call_count == proto.discovery_packets * discovery_ports


async def test_discover_datagram_received(
    mocker: MockerFixture, discovery_data: dict
) -> None:
    """Verify that datagram received fills discovered_devices."""
    proto = _DiscoverProtocol()

    mocker.patch.object(XorEncryption, "decrypt")

    addr = "127.0.0.1"
    port = 20002 if "result" in discovery_data else 9999

    mocker.patch("kasa.discover.json_loads", return_value=discovery_data)
    proto.datagram_received("<placeholder data>", (addr, port))

    addr2 = "127.0.0.2"
    mocker.patch("kasa.discover.json_loads", return_value=UNSUPPORTED)
    proto.datagram_received("<placeholder data>", (addr2, 20002))

    # Check that device in discovered_devices is initialized correctly
    assert len(proto.discovered_devices) == 1
    # Check that unsupported device is 1
    assert len(proto.unsupported_device_exceptions) == 1
    dev = proto.discovered_devices[addr]
    assert issubclass(dev.__class__, Device)
    assert dev.host == addr


@pytest.mark.parametrize(("msg", "data"), INVALIDS)
async def test_discover_invalid_responses(
    msg: str, data: dict, mocker: MockerFixture
) -> None:
    """Verify that we don't crash whole discovery if some devices in the network are sending unexpected data."""
    proto = _DiscoverProtocol()
    mocker.patch("kasa.discover.json_loads", return_value=data)
    mocker.patch.object(XorEncryption, "encrypt")
    mocker.patch.object(XorEncryption, "decrypt")

    proto.datagram_received(data, ("127.0.0.1", 9999))
    assert len(proto.discovered_devices) == 0


AUTHENTICATION_DATA_KLAP = {
    "result": {
        "device_id": "xx",
        "owner": "xx",
        "device_type": "IOT.SMARTPLUGSWITCH",
        "device_model": "HS100(UK)",
        "ip": "127.0.0.1",
        "mac": "12-34-56-78-90-AB",
        "is_support_iot_cloud": True,
        "obd_src": "tplink",
        "factory_default": False,
        "mgt_encrypt_schm": {
            "is_support_https": False,
            "encrypt_type": "KLAP",
            "http_port": 80,
        },
    },
    "error_code": 0,
}


@new_discovery
async def test_discover_single_authentication(
    discovery_mock, mocker: MockerFixture
) -> None:
    """Make sure that discover_single handles authenticating devices correctly."""
    host = "127.0.0.1"
    discovery_mock.ip = host
    device_class = Discover._get_device_class(discovery_mock.discovery_data)
    mocker.patch.object(
        device_class,
        "update",
        side_effect=AuthenticationError("Failed to authenticate"),
    )

    with pytest.raises(  # noqa: PT012
        AuthenticationError,
        match="Failed to authenticate",
    ):
        device = await Discover.discover_single(
            host, credentials=Credentials("foo", "bar")
        )
        await device.update()

    mocker.patch.object(device_class, "update")
    device = await Discover.discover_single(host, credentials=Credentials("foo", "bar"))
    await device.update()
    assert isinstance(device, device_class)


@new_discovery
async def test_device_update_from_new_discovery_info(discovery_mock) -> None:
    """Make sure that new discovery devices update from discovery info correctly."""
    discovery_data = discovery_mock.discovery_data
    device_class = Discover._get_device_class(discovery_data)
    device = device_class("127.0.0.1")
    discover_info = DiscoveryResult.from_dict(discovery_data["result"])

    device.update_from_discover_info(discovery_data["result"])

    assert device.mac == discover_info.mac.replace("-", ":")
    no_region_model, _, _ = discover_info.device_model.partition("(")
    assert device.model == no_region_model

    # TODO implement requires_update for SmartDevice
    if isinstance(device, IotDevice):
        with pytest.raises(
            KasaException,
            match=re.escape("You need to await update() to access the data"),
        ):
            assert device.modules


async def test_discover_single_http_client(
    discovery_mock, mocker: MockerFixture
) -> None:
    """Make sure that discover_single returns an initialized SmartDevice instance."""
    host = "127.0.0.1"
    discovery_mock.ip = host

    http_client = aiohttp.ClientSession()

    x: Device = await Discover.discover_single(host)

    assert x.config.uses_http == (discovery_mock.default_port != 9999)

    if discovery_mock.default_port != 9999:
        assert x.protocol._transport._http_client.client != http_client
        x.config.http_client = http_client
        assert x.protocol._transport._http_client.client == http_client


async def test_discover_http_client(discovery_mock, mocker: MockerFixture) -> None:
    """Make sure that discover returns an initialized SmartDevice instance."""
    host = "127.0.0.1"
    discovery_mock.ip = host

    http_client = aiohttp.ClientSession()

    devices = await Discover.discover(discovery_timeout=0)
    x: Device = devices[host]
    assert x.config.uses_http == (discovery_mock.default_port != 9999)

    if discovery_mock.default_port != 9999:
        assert x.protocol._transport._http_client.client != http_client
        x.config.http_client = http_client
        assert x.protocol._transport._http_client.client == http_client


LEGACY_DISCOVER_DATA = {
    "system": {
        "get_sysinfo": {
            "alias": "#MASKED_NAME#",
            "dev_name": "Smart Wi-Fi Plug",
            "deviceId": "0000000000000000000000000000000000000000",
            "err_code": 0,
            "hwId": "00000000000000000000000000000000",
            "hw_ver": "0.0",
            "mac": "00:00:00:00:00:00",
            "mic_type": "IOT.SMARTPLUGSWITCH",
            "model": "HS100(UK)",
            "sw_ver": "1.1.0 Build 201016 Rel.175121",
            "updating": 0,
        }
    }
}


class FakeDatagramTransport(asyncio.DatagramTransport):
    GHOST_PORT = 8888

    def __init__(self, dp, port, do_not_reply_count, unsupported=False) -> None:
        self.dp = dp
        self.port = port
        self.do_not_reply_count = do_not_reply_count
        self.send_count = 0
        if port == 9999:
            self.datagram = XorEncryption.encrypt(json_dumps(LEGACY_DISCOVER_DATA))[4:]
        elif port == 20002:
            discovery_data = UNSUPPORTED if unsupported else AUTHENTICATION_DATA_KLAP
            self.datagram = (
                b"\x02\x00\x00\x01\x01[\x00\x00\x00\x00\x00\x00W\xcev\xf8"
                + json_dumps(discovery_data).encode()
            )
        else:
            self.datagram = {"foo": "bar"}

    def get_extra_info(self, name, default=None):
        return MagicMock()

    def sendto(self, data, addr=None):
        ip, port = addr
        if port == self.port or self.port == self.GHOST_PORT:
            self.send_count += 1
            if self.send_count > self.do_not_reply_count:
                self.dp.datagram_received(self.datagram, (ip, self.port))


@pytest.mark.parametrize("port", [9999, 20002])
@pytest.mark.parametrize("do_not_reply_count", [0, 1, 2, 3, 4])
async def test_do_discover_drop_packets(
    mocker: MockerFixture, port: int, do_not_reply_count: int
) -> None:
    """Make sure that _DiscoverProtocol handles authenticating devices correctly."""
    host = "127.0.0.1"
    discovery_timeout = 0

    dp = _DiscoverProtocol(
        target=host,
        discovery_timeout=discovery_timeout,
        discovery_packets=5,
    )
    ft = FakeDatagramTransport(dp, port, do_not_reply_count)
    dp.connection_made(ft)

    await dp.wait_for_discovery_to_complete()

    await asyncio.sleep(0)
    assert ft.send_count == do_not_reply_count + 1
    assert dp.discover_task.done()
    assert dp.discover_task.cancelled()


@pytest.mark.parametrize(
    ("port", "will_timeout"),
    [(FakeDatagramTransport.GHOST_PORT, True), (20002, False)],
    ids=["unknownport", "unsupporteddevice"],
)
async def test_do_discover_invalid(
    mocker: MockerFixture, port: int, will_timeout: bool
) -> None:
    """Make sure that _DiscoverProtocol handles invalid devices correctly."""
    host = "127.0.0.1"
    discovery_timeout = 0

    dp = _DiscoverProtocol(
        target=host,
        discovery_timeout=discovery_timeout,
        discovery_packets=5,
    )
    ft = FakeDatagramTransport(dp, port, 0, unsupported=True)
    dp.connection_made(ft)

    await dp.wait_for_discovery_to_complete()
    await asyncio.sleep(0)
    assert dp.discover_task.done()
    assert dp.discover_task.cancelled() != will_timeout


async def test_discover_propogates_task_exceptions(discovery_mock) -> None:
    """Make sure that discover propogates callback exceptions."""
    discovery_timeout = 0

    async def on_discovered(dev):
        raise KasaException("Dummy exception")

    with pytest.raises(KasaException):
        await Discover.discover(
            discovery_timeout=discovery_timeout, on_discovered=on_discovered
        )


async def test_do_discover_no_connection(mocker: MockerFixture) -> None:
    """Make sure that if the datagram connection doesnt start a TimeoutError is raised."""
    host = "127.0.0.1"
    discovery_timeout = 0
    mocker.patch.object(_DiscoverProtocol, "DISCOVERY_START_TIMEOUT", 0)
    dp = _DiscoverProtocol(
        target=host,
        discovery_timeout=discovery_timeout,
        discovery_packets=5,
    )
    # Normally tests would simulate connection as per below
    # ft = FakeDatagramTransport(dp, port, 0, unsupported=True)
    # dp.connection_made(ft)

    with pytest.raises(asyncio.TimeoutError):
        await dp.wait_for_discovery_to_complete()


async def test_do_discover_external_cancel(mocker: MockerFixture) -> None:
    """Make sure that a cancel other than when target is discovered propogates."""
    host = "127.0.0.1"
    discovery_timeout = 1

    dp = _DiscoverProtocol(
        target=host,
        discovery_timeout=discovery_timeout,
        discovery_packets=1,
    )
    # Normally tests would simulate connection as per below
    ft = FakeDatagramTransport(dp, 9999, 1, unsupported=True)
    dp.connection_made(ft)

    with pytest.raises(asyncio.TimeoutError):
        async with asyncio_timeout(0):
            await dp.wait_for_discovery_to_complete()


@pytest.mark.xdist_group(name="caplog")
async def test_discovery_redaction(
    discovery_mock, caplog: pytest.LogCaptureFixture
) -> None:
    """Test query sensitive info redaction."""
    mac = "12:34:56:78:9A:BC"

    if discovery_mock.default_port == 9999:
        sysinfo = discovery_mock.discovery_data["system"]["get_sysinfo"]
        if "mac" in sysinfo:
            sysinfo["mac"] = mac
        elif "mic_mac" in sysinfo:
            sysinfo["mic_mac"] = mac
    else:
        discovery_mock.discovery_data["result"]["mac"] = mac

    # Info no message logging
    caplog.set_level(logging.INFO)
    await Discover.discover()

    assert mac not in caplog.text

    caplog.set_level(logging.DEBUG)

    # Debug no redaction
    caplog.clear()
    Discover._redact_data = False
    await Discover.discover()
    assert mac in caplog.text

    # Debug redaction
    caplog.clear()
    Discover._redact_data = True
    await Discover.discover()
    assert mac not in caplog.text
    assert "12:34:56:00:00:00" in caplog.text


async def test_discovery_decryption() -> None:
    """Test discovery decryption."""
    key = b"8\x89\x02\xfa\xf5Xs\x1c\xa1 H\x9a\x82\xc7\xd9\t"
    iv = b"9=\xf8\x1bS\xcd0\xb5\x89i\xba\xfd^9\x9f\xfa"
    key_iv = key + iv

    _AesDiscoveryQuery.generate_query()
    keypair = _AesDiscoveryQuery.keypair

    padding = asymmetric_padding.OAEP(
        mgf=asymmetric_padding.MGF1(algorithm=hashes.SHA1()),  # noqa: S303
        algorithm=hashes.SHA1(),  # noqa: S303
        label=None,
    )
    encrypted_key_iv = keypair.public_key.encrypt(key_iv, padding)
    encrypted_key_iv_b4 = base64.b64encode(encrypted_key_iv)
    encryption_session = AesEncyptionSession(key_iv[:16], key_iv[16:])

    data_dict = {"foo": 1, "bar": 2}
    data = json.dumps(data_dict)
    encypted_data = encryption_session.encrypt(data.encode())

    encrypt_info = {
        "data": encypted_data.decode(),
        "key": encrypted_key_iv_b4.decode(),
        "sym_schm": "AES",
    }
    info = {**UNSUPPORTED["result"], "encrypt_info": encrypt_info}
    dr = DiscoveryResult.from_dict(info)
    Discover._decrypt_discovery_data(dr)
    assert dr.decrypted_data == data_dict


async def test_discover_try_connect_all(discovery_mock, mocker: MockerFixture) -> None:
    """Probe fixture routes while excluding cameras that need TPAP metadata."""
    if "result" in discovery_mock.discovery_data:
        dev_class = get_device_class_from_family(
            discovery_mock.device_type, https=discovery_mock.https
        )
        cparams = DeviceConnectionParameters.from_values(
            discovery_mock.device_type,
            discovery_mock.encrypt_type,
            login_version=discovery_mock.login_version,
            https=discovery_mock.https,
            http_port=discovery_mock.http_port,
            tpap=discovery_mock.tpap,
        )
        protocol = get_protocol(
            DeviceConfig(discovery_mock.ip, connection_type=cparams)
        )
        protocol_class = protocol.__class__
        transport_class = protocol._transport.__class__
    else:
        dev_class = get_device_class_from_sys_info(discovery_mock.discovery_data)
        protocol_class = IotProtocol
        transport_class = XorTransport

    default_port = discovery_mock.default_port

    async def _query(self, *args, **kwargs):
        if (
            self.__class__ is protocol_class
            and self._transport.__class__ is transport_class
            and self._transport._port == default_port
        ):
            return discovery_mock.query_data
        raise KasaException("Unable to execute query")

    async def _update(self, *args, **kwargs) -> None:
        if (
            self.protocol.__class__ is protocol_class
            and self.protocol._transport.__class__ is transport_class
            and self.protocol._transport._port == default_port
        ):
            return

        raise KasaException("Unable to execute update")

    mocker.patch("kasa.IotProtocol.query", new=_query)
    mocker.patch("kasa.SmartProtocol.query", new=_query)
    mocker.patch.object(dev_class, "update", new=_update)

    async with aiohttp.ClientSession() as session:
        dev = await Discover.try_connect_all(discovery_mock.ip, http_client=session)

        if transport_class is TpapCameraTransport and dev_class is SmartCamDevice:
            assert dev is None
            return

        assert dev
        assert isinstance(dev, dev_class)
        assert isinstance(dev.protocol, protocol_class)
        assert isinstance(dev.protocol._transport, transport_class)
        assert dev.config.uses_http is (transport_class != XorTransport)
        if transport_class != XorTransport:
            assert dev.protocol._transport._http_client.client == session


async def test_discovery_device_repr(discovery_mock, mocker: MockerFixture) -> None:
    """Test that repr works when only discovery data is available."""
    host = "foobar"
    ip = "127.0.0.1"

    discovery_mock.ip = ip
    device_class = Discover._get_device_class(discovery_mock.discovery_data)
    update_mock = mocker.patch.object(device_class, "update")

    dev = await Discover.discover_single(host, credentials=Credentials())
    assert update_mock.call_count == 0

    repr_ = repr(dev)
    assert dev.host in repr_
    assert str(dev.device_type) in repr_
    assert dev.model in repr_

    # For IOT devices, _last_update is filled from the discovery data
    if dev._last_update:
        assert "update() needed" not in repr_
    else:
        assert "update() needed" in repr_


async def test_connection_parameters_from_encrypt_type_list_only():
    """Cameras that send only the encrypt_type list are treated as AES login."""
    result = {
        "device_type": "SMART.IPCAMERA",
        "device_model": "C460",
        "device_id": "0000000000000000000000000000000000000000",
        "ip": "127.0.0.123",
        "mac": "7C-F1-7E-00-00-00",
        "mgt_encrypt_schm": {"is_support_https": True},
        "encrypt_type": ["3"],
        "firmware_version": "1.2.2 Build 260416 Rel.13928n",
        "hardware_version": "1.0",
    }
    params = Discover._get_connection_parameters(DiscoveryResult.from_dict(result))

    assert params.device_family is DeviceFamily.SmartIpCamera
    assert params.encryption_type is DeviceEncryptionType.Aes
    assert params.login_version == 3
    assert params.https is True

    # Without the "3" hint the device is still reported as unsupported
    result["encrypt_type"] = ["9"]
    with pytest.raises(UnsupportedDeviceError, match="no encryption type"):
        Discover._get_connection_parameters(DiscoveryResult.from_dict(result))


@pytest.mark.parametrize("metadata_available", [True, False])
async def test_try_connect_all_tpap_uses_http_metadata(
    mocker: MockerFixture, metadata_available: bool
) -> None:
    """Exercise discovery through the real transport with and without metadata."""
    device = MockTpapDevice(
        replies=None
        if metadata_available
        else {"discover": {"error_code": 0, "result": {}}}
    )
    mocker.patch.object(aiohttp.ClientSession, "post", side_effect=device.post)
    protocol_factory = mocker.patch("kasa.discover.get_protocol", wraps=get_protocol)
    discover = mocker.patch.object(Discover, "discover")
    discover_single = mocker.patch.object(Discover, "discover_single")
    original_connect = device_factory._connect

    async def connect(config, protocol):
        ctype = config.connection_type
        if (
            ctype.encryption_type is DeviceEncryptionType.Tpap
            and ctype.device_family is DeviceFamily.SmartTapoPlug
        ):
            return await original_connect(config, protocol)
        raise KasaException("not this one")

    async def update(self):
        await self.protocol.query(DUMMY_QUERY)

    mocker.patch.object(device_factory, "_connect", connect)
    mocker.patch.object(SmartDevice, "update", update)
    on_attempt = MagicMock()

    dev = await Discover.try_connect_all(
        "127.0.0.1", credentials=CREDENTIALS, on_attempt=on_attempt
    )
    if metadata_available:
        assert isinstance(dev, SmartDevice)
        assert type(dev.protocol._transport) is TpapTransport
        assert dev.config.connection_type.tpap is None
        assert device.calls == Counter(
            discover=1, pake_register=1, pake_share=1, request=1
        )
        on_attempt.assert_called_with(
            ConnectAttempt(SmartProtocol, TpapTransport, SmartDevice, False), True
        )
    else:
        assert dev is None
        assert device.calls == Counter(discover=1)

    assert all(
        config.connection_type.device_family
        not in {DeviceFamily.SmartIpCamera, DeviceFamily.IotIpCamera}
        for (config,), _ in protocol_factory.call_args_list
        if config.connection_type.encryption_type is DeviceEncryptionType.Tpap
    )
    discover.assert_not_called()
    discover_single.assert_not_called()


_TPAP_CANDIDATES = [
    ConnectAttempt(SmartProtocol, TpapTransport, SmartDevice, False),
    ConnectAttempt(SmartProtocol, TpapVacuumTransport, SmartDevice, True),
    ConnectAttempt(IotProtocol, TpapKasaTransport, IotPlug, False),
]


@pytest.mark.parametrize(
    ("error", "stop"),
    [
        pytest.param(
            AuthenticationError("refused", error_code=SmartErrorCode.STAT_ACCESS_ERROR),
            True,
            id="refused",
        ),
        pytest.param(
            DeviceError("locked", error_code=SmartErrorCode.DEVICE_BLOCKED),
            True,
            id="locked",
        ),
        pytest.param(
            AuthenticationError("login failed", error_code=SmartErrorCode.LOGIN_ERROR),
            True,
            id="login-failed",
        ),
        pytest.param(KasaException("not this one"), False, id="other"),
        pytest.param(
            DeviceError("expired", error_code=SmartErrorCode.SESSION_EXPIRED),
            False,
            id="device-error",
        ),
        pytest.param(
            AuthenticationError("no credentials to log in with"),
            False,
            id="refused-locally",
        ),
    ],
)
async def test_try_connect_all_tpap_refusal(
    mocker: MockerFixture, error: KasaException, stop: bool
) -> None:
    """Stop probing TPAP after a refusal or lockout reported by a device."""
    created: list[tuple[BaseProtocol, MagicMock]] = []

    def create_protocol(config, *, strict=False):
        protocol = get_protocol(config, strict=strict)
        if protocol is not None:
            created.append((protocol, mocker.spy(protocol, "close")))
        return protocol

    async def connect(config, protocol):
        if config.connection_type.encryption_type is DeviceEncryptionType.Tpap:
            raise error
        raise KasaException("not this one")

    mocker.patch("kasa.discover.get_protocol", side_effect=create_protocol)
    mocker.patch.object(device_factory, "_connect", connect)
    on_attempt = MagicMock()
    assert (
        await Discover.try_connect_all(
            "127.0.0.1", credentials=CREDENTIALS, on_attempt=on_attempt
        )
        is None
    )

    # One callback per attempt; TPAP goes last and stops after a refusal
    attempts = [attempt for (attempt, success), _ in on_attempt.call_args_list]
    assert not any(success for (_, success), _ in on_attempt.call_args_list)
    tpap_attempts = [attempt for attempt in attempts if attempt in _TPAP_CANDIDATES]
    assert attempts[len(attempts) - len(tpap_attempts) :] == tpap_attempts
    if stop:
        assert len(tpap_attempts) == 1
    else:
        assert Counter(tpap_attempts) == Counter(_TPAP_CANDIDATES)

    # Every candidate is closed once, including TPAP ones skipped after a refusal
    closed = [protocol for protocol, close in created if close.await_count]
    assert all(close.await_count <= 1 for _, close in created)
    assert len(closed) == len(attempts) + len(_TPAP_CANDIDATES) - len(tpap_attempts)
    assert Counter(
        (
            type(protocol),
            type(protocol._transport),
            protocol.config.connection_type.https,
        )
        for protocol in closed
        if protocol.config.connection_type.encryption_type is DeviceEncryptionType.Tpap
    ) == Counter(
        (candidate.protocol, candidate.transport, candidate.https)
        for candidate in _TPAP_CANDIDATES
    )


async def test_connection_parameters_unsupported_encrypt_type():
    """An unknown encrypt_type is named in the error."""
    result = {
        "device_type": "SMART.TAPOROBOVAC",
        "device_model": "RV20 Max Plus(EU)",
        "device_id": "0000000000000000000000000000000000000000",
        "ip": "127.0.0.123",
        "mac": "B0-19-21-00-00-00",
        "mgt_encrypt_schm": {
            "is_support_https": True,
            "http_port": 4433,
            "encrypt_type": "FOO",
            "lv": 2,
        },
    }
    with pytest.raises(
        UnsupportedEncryptionError,
        match=(
            r"^Device 127\.0\.0\.123 \(SMART\.TAPOROBOVAC\) uses unsupported "
            r"encryption type FOO, enabling third-party compatibility"
        ),
    ) as exc_info:
        Discover._get_connection_parameters(DiscoveryResult.from_dict(result))
    assert exc_info.value.host == "127.0.0.123"
    assert exc_info.value.discovery_result
    assert exc_info.value.encryption_type == "FOO"
