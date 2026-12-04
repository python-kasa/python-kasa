"""Module for testing device factory.

As this module tests the factory with discovery data and expects update to be
called on devices it uses the discovery_mock handles all the patching of the
query methods without actually replacing the device protocol class with one of
the testing fake protocols.
"""

import json
import logging
from typing import cast

import aiohttp
import pytest  # type: ignore # https://github.com/pytest-dev/pytest/issues/3342
from pytest_mock import MockerFixture

from kasa import (
    BaseProtocol,
    Credentials,
    Discover,
    IotProtocol,
    KasaException,
    SmartCamProtocol,
    SmartProtocol,
    UnsupportedDeviceError,
)
from kasa.device_factory import (
    Device,
    IotDevice,
    IotDimmer,
    IotPlug,
    SmartCamDevice,
    SmartDevice,
    connect,
    get_device_class_from_family,
    get_device_class_from_sys_info,
    get_protocol,
)
from kasa.deviceconfig import (
    DeviceConfig,
    DeviceConnectionParameters,
    DeviceEncryptionType,
    DeviceFamily,
)
from kasa.discover import DiscoveryResult
from kasa.iot import IotLightStrip
from kasa.transports import (
    AesTransport,
    BaseTransport,
    KlapTransport,
    KlapTransportV2,
    LinkieTransportV2,
    SslAesTransport,
    SslTransport,
    TpapCameraTransport,
    TpapKasaTransport,
    TpapTransport,
    TpapVacuumTransport,
    XorTransport,
)

from .conftest import DISCOVERY_MOCK_IP, load_fixture

# Device Factory tests are not relevant for real devices which run against
# a single device that has already been created via the factory.
pytestmark = [pytest.mark.requires_dummy]


def _get_connection_type_device_class(discovery_info: dict):
    if "result" in discovery_info:
        device_class = Discover._get_device_class(discovery_info)
        dr = DiscoveryResult.from_dict(discovery_info["result"])

        connection_type = Discover._get_connection_parameters(dr)
    else:
        connection_type = DeviceConnectionParameters.from_values(
            DeviceFamily.IotSmartPlugSwitch.value, DeviceEncryptionType.Xor.value
        )
        device_class = Discover._get_device_class(discovery_info)

    return connection_type, device_class


async def test_connect(
    discovery_mock,
    mocker: MockerFixture,
) -> None:
    """Test that if the protocol is passed in it gets set correctly."""
    host = DISCOVERY_MOCK_IP
    ctype, device_class = _get_connection_type_device_class(
        discovery_mock.discovery_data
    )

    config = DeviceConfig(
        host=host, credentials=Credentials("foor", "bar"), connection_type=ctype
    )
    protocol_class = get_protocol(config).__class__
    close_mock = mocker.patch.object(protocol_class, "close")
    # mocker.patch.object(SmartDevice, "update")
    # mocker.patch.object(Device, "update")
    dev = await connect(
        config=config,
    )
    assert isinstance(dev, device_class)
    assert isinstance(dev.protocol, protocol_class)

    assert dev.config == config
    assert close_mock.call_count == 0
    await dev.disconnect()
    assert close_mock.call_count == 1


@pytest.mark.parametrize("custom_port", [123, None])
async def test_connect_custom_port(
    discovery_mock, mocker: MockerFixture, custom_port: int | None
) -> None:
    """Make sure that connect returns an initialized SmartDevice instance."""
    host = DISCOVERY_MOCK_IP

    discovery_data = discovery_mock.discovery_data
    ctype, _ = _get_connection_type_device_class(discovery_data)
    config = DeviceConfig(
        host=host,
        port_override=custom_port,
        connection_type=ctype,
        credentials=Credentials("dummy_user", "dummy_password"),
    )
    default_port = discovery_mock.default_port

    ctype, _ = _get_connection_type_device_class(discovery_data)

    dev = await connect(config=config)
    assert issubclass(dev.__class__, Device)
    assert dev.port == custom_port or dev.port == default_port


@pytest.mark.xdist_group(name="caplog")
async def test_connect_logs_connect_time(
    discovery_mock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that the connect time is logged when debug logging is enabled."""
    discovery_data = discovery_mock.discovery_data
    ctype, _ = _get_connection_type_device_class(discovery_data)

    host = DISCOVERY_MOCK_IP
    config = DeviceConfig(
        host=host, credentials=Credentials("foor", "bar"), connection_type=ctype
    )
    caplog.set_level(logging.DEBUG, logger="kasa")
    await connect(
        config=config,
    )
    assert "seconds to update" in caplog.text


async def test_connect_query_fails(discovery_mock, mocker: MockerFixture) -> None:
    """Make sure that connect fails when query fails."""
    host = DISCOVERY_MOCK_IP
    discovery_data = discovery_mock.discovery_data
    mocker.patch("kasa.IotProtocol.query", side_effect=KasaException)
    mocker.patch("kasa.SmartProtocol.query", side_effect=KasaException)

    ctype, _ = _get_connection_type_device_class(discovery_data)
    config = DeviceConfig(
        host=host, credentials=Credentials("foor", "bar"), connection_type=ctype
    )
    protocol_class = get_protocol(config).__class__
    close_mock = mocker.patch.object(protocol_class, "close")
    assert close_mock.call_count == 0
    with pytest.raises(KasaException):
        await connect(config=config)
    assert close_mock.call_count == 1


async def test_connect_http_client(discovery_mock, mocker: MockerFixture) -> None:
    """Make sure that discover_single returns an initialized SmartDevice instance."""
    host = DISCOVERY_MOCK_IP
    discovery_data = discovery_mock.discovery_data
    ctype, _ = _get_connection_type_device_class(discovery_data)

    http_client = aiohttp.ClientSession()

    config = DeviceConfig(
        host=host, credentials=Credentials("foor", "bar"), connection_type=ctype
    )
    dev = await connect(config=config)
    if ctype.encryption_type != DeviceEncryptionType.Xor:
        http_client_wrap = dev.protocol._transport._http_client  # type: ignore[attr-defined]
        assert http_client_wrap.client != http_client
    await dev.disconnect()

    config = DeviceConfig(
        host=host,
        credentials=Credentials("foor", "bar"),
        connection_type=ctype,
        http_client=http_client,
    )
    dev = await connect(config=config)
    if ctype.encryption_type != DeviceEncryptionType.Xor:
        http_client_wrap = dev.protocol._transport._http_client  # type: ignore[attr-defined]
        assert http_client_wrap.client == http_client
    await dev.disconnect()
    await http_client.close()


async def test_device_types(dev: Device) -> None:
    await dev.update()
    if isinstance(dev, SmartCamDevice):
        res = SmartCamDevice._get_device_type_from_sysinfo(dev.sys_info)
    elif isinstance(dev, SmartDevice):
        assert dev._discovery_info
        device_type = cast(str, dev._discovery_info["device_type"])
        res = SmartDevice._get_device_type_from_components(
            list(dev._components.keys()), device_type
        )
    else:
        res = IotDevice._get_device_type_from_sys_info(dev._last_update)

    assert dev.device_type == res


def test_device_class_from_unsupported_legacy_camera() -> None:
    """IOT.IPCAMERA sysinfo raises UnsupportedDeviceError instead of KeyError."""
    info = {
        "system": {
            "get_sysinfo": {
                "system": {
                    "type": "IOT.IPCAMERA",
                    "model": "EC60(US)",
                    "alias": "Kasa Cam",
                    "dev_name": "Kasa Spot",
                }
            }
        }
    }
    with pytest.raises(UnsupportedDeviceError, match="Unsupported device type"):
        get_device_class_from_sys_info(info)
    with pytest.raises(UnsupportedDeviceError, match="Unsupported device type"):
        Discover._get_device_class(info)


@pytest.mark.xdist_group(name="caplog")
async def test_device_class_from_unknown_family(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify that unknown SMART devices yield a warning and fallback to SmartDevice."""
    dummy_name = "SMART.foo"
    with caplog.at_level(logging.DEBUG):
        assert get_device_class_from_family(dummy_name, https=False) == SmartDevice
    assert f"Unknown SMART device with {dummy_name}" in caplog.text


# Aliases to make the test params more readable
CP = DeviceConnectionParameters
DF = DeviceFamily
ET = DeviceEncryptionType


@pytest.mark.parametrize(
    ("conn_params", "expected_protocol", "expected_transport"),
    [
        pytest.param(
            CP(DF.SmartIpCamera, ET.Aes, https=True),
            SmartCamProtocol,
            SslAesTransport,
            id="smartcam",
        ),
        pytest.param(
            CP(DF.SmartTapoHub, ET.Aes, https=True),
            SmartCamProtocol,
            SslAesTransport,
            id="smartcam-hub",
        ),
        pytest.param(
            CP(DF.SmartTapoDoorbell, ET.Aes, https=True),
            SmartCamProtocol,
            SslAesTransport,
            id="smartcam-doorbell",
        ),
        pytest.param(
            CP(DF.SmartIpCamera, ET.Tpap, https=True),
            SmartCamProtocol,
            TpapCameraTransport,
            id="smartcam-tpap",
        ),
        pytest.param(
            CP(DF.SmartTapoDoorbell, ET.Tpap, https=True),
            SmartCamProtocol,
            TpapCameraTransport,
            id="smartcam-doorbell-tpap",
        ),
        pytest.param(
            CP(DF.SmartTapoHub, ET.Tpap, https=True),
            SmartCamProtocol,
            TpapCameraTransport,
            id="smartcam-hub-tpap",
        ),
        pytest.param(
            CP(DF.SmartTapoHub, ET.Tpap, https=False),
            SmartProtocol,
            TpapTransport,
            id="smart-hub-tpap",
        ),
        pytest.param(
            CP(DF.IotIpCamera, ET.Aes, https=True),
            IotProtocol,
            LinkieTransportV2,
            id="kasacam",
        ),
        pytest.param(
            CP(DF.IotIpCamera, ET.Tpap, https=True),
            None,
            None,
            id="kasacam-tpap-unsupported",
        ),
        pytest.param(
            CP(DF.SmartTapoRobovac, ET.Aes, https=True),
            SmartProtocol,
            SslTransport,
            id="robovac",
        ),
        pytest.param(
            CP(DF.IotSmartPlugSwitch, ET.Klap, https=False),
            IotProtocol,
            KlapTransport,
            id="iot-klap",
        ),
        pytest.param(
            CP(DF.IotSmartPlugSwitch, ET.Klap, login_version=1, https=False),
            IotProtocol,
            KlapTransport,
            id="iot-klap-v1",
        ),
        pytest.param(
            CP(DF.IotSmartPlugSwitch, ET.Klap, login_version=2, https=False),
            IotProtocol,
            KlapTransportV2,
            id="iot-klap-v2",
        ),
        pytest.param(
            CP(DF.IotSmartPlugSwitch, ET.Xor, https=False),
            IotProtocol,
            XorTransport,
            id="iot-xor",
        ),
        pytest.param(
            CP(DF.IotSmartBulb, ET.Tpap, https=False),
            IotProtocol,
            TpapKasaTransport,
            id="iot-tpap",
        ),
        pytest.param(
            CP(DF.IotSmartPlugSwitch, ET.Tpap, https=False),
            IotProtocol,
            TpapKasaTransport,
            id="iot-plug-tpap",
        ),
        pytest.param(
            CP(DF.IotSmartPlugSwitch, ET.Tpap, https=True),
            None,
            None,
            id="iot-tpap-https-unsupported",
        ),
        pytest.param(
            CP(DF.SmartTapoPlug, ET.Aes, https=False),
            SmartProtocol,
            AesTransport,
            id="smart-aes",
        ),
        pytest.param(
            CP(DF.SmartTapoPlug, ET.Klap, https=False),
            SmartProtocol,
            KlapTransportV2,
            id="smart-klap",
        ),
        pytest.param(
            CP(DF.SmartTapoChime, ET.Klap, https=False),
            SmartProtocol,
            KlapTransportV2,
            id="smart-chime",
        ),
        pytest.param(
            CP(DF.SmartTapoPlug, ET.Tpap, https=False),
            SmartProtocol,
            TpapTransport,
            id="smart-tpap",
        ),
        pytest.param(
            CP(DF.SmartTapoPlug, ET.Tpap, https=True),
            SmartProtocol,
            TpapTransport,
            id="smart-tpap-https",
        ),
        pytest.param(
            CP(DF.SmartKasaSwitch, ET.Tpap, https=False),
            SmartProtocol,
            TpapTransport,
            id="smart-kasa-tpap",
        ),
        pytest.param(
            CP(DF.SmartTapoRobovac, ET.Tpap, https=True),
            SmartProtocol,
            TpapVacuumTransport,
            id="vacuum-tpap",
        ),
    ],
)
async def test_get_protocol(
    conn_params: DeviceConnectionParameters,
    expected_protocol: type[BaseProtocol] | None,
    expected_transport: type[BaseTransport] | None,
) -> None:
    """Test get_protocol returns the right protocol."""
    config = DeviceConfig("127.0.0.1", connection_type=conn_params)
    # TPAP routes are the same in strict mode, which try_connect_all uses
    strict_modes = [False, True] if conn_params.encryption_type is ET.Tpap else [False]
    for strict in strict_modes:
        protocol = get_protocol(config, strict=strict)
        if expected_protocol is None:
            assert protocol is None
            continue
        assert type(protocol) is expected_protocol
        assert type(protocol._transport) is expected_transport


async def test_connect_iot_klap_dimmer_classification(mocker):
    """Test that IOT dimmers reached via KLAP initialize IotDimmer.

    Regression test for the bug where `_connect` only queried sysinfo for
    IOT devices reached via XorTransport, so KLAP-authenticated
    IOT.SMARTPLUGSWITCH devices were always classified incorrectly as IotPlugs.
    """
    dimmer_sysinfo = {
        "system": {
            "get_sysinfo": {
                "sw_ver": "1.1.4 Build 241220 Rel.171050",
                "hw_ver": "3.0",
                "model": "HS220(US)",
                "deviceId": "0" * 40,
                "hwId": "0" * 32,
                "fwId": "0" * 32,
                "oemId": "0" * 32,
                "alias": "Dimmer under test",
                "dev_name": "Wi-Fi Smart Dimmer",
                "mic_type": "IOT.SMARTPLUGSWITCH",
                "relay_state": 0,
                "brightness": 25,
                "on_time": 0,
                "active_mode": "none",
                "feature": "TIM",
                "updating": 0,
                "rssi": -60,
                "led_off": 0,
                "latitude_i": 0,
                "longitude_i": 0,
                "err_code": 0,
            }
        }
    }

    mocker.patch("kasa.IotProtocol.query", return_value=dimmer_sysinfo)
    # Avoid touching the wire on the update() that runs after class selection.
    mocker.patch.object(IotDevice, "update", return_value=None)

    ctype = DeviceConnectionParameters(
        device_family=DeviceFamily.IotSmartPlugSwitch,
        encryption_type=DeviceEncryptionType.Klap,
        login_version=2,
        https=False,
    )
    config = DeviceConfig(
        host=DISCOVERY_MOCK_IP,
        credentials=Credentials("user", "pass"),
        connection_type=ctype,
    )
    dev = await connect(config=config)
    try:
        assert isinstance(dev, IotDimmer), (
            f"HS220 via KLAP must be IotDimmer, got {type(dev).__name__}"
        )
        assert not isinstance(dev, IotPlug) or isinstance(dev, IotDimmer)
    finally:
        await dev.disconnect()


async def test_connect_iot_tpap_uses_sysinfo_class(mocker):
    """IOT over TPAP picks the class from sysinfo, so strips get IotLightStrip."""
    sysinfo = json.loads(load_fixture("iot", "KL420L5(US)_1.0_1.0.2.json"))
    config = DeviceConfig(
        "127.0.0.1",
        credentials=Credentials("user", "pass"),
        connection_type=CP(DF.IotSmartBulb, ET.Tpap, login_version=2, https=False),
    )
    query = mocker.patch("kasa.IotProtocol.query", return_value=sysinfo)
    update = mocker.patch("kasa.iot.IotLightStrip.update")

    dev = await connect(config=config)

    assert isinstance(dev, IotLightStrip)
    assert isinstance(dev.protocol._transport, TpapKasaTransport)
    query.assert_called_once()
    update.assert_called_once()
    await dev.disconnect()
