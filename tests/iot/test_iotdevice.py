"""Module for common iotdevice tests."""

import re
import time
from datetime import datetime

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_mock import MockerFixture
from voluptuous import (
    REMOVE_EXTRA,
    All,
    Any,
    Boolean,
    In,
    Invalid,
    Optional,
    Range,
    Schema,
)

from kasa import DeviceType, KasaException, Module
from kasa.exceptions import AuthenticationError, TimeoutError
from kasa.iot import IotDevice
from kasa.iot.iotmodule import _merge_dict
from kasa.iot.modules import Time
from tests.conftest import get_device_for_fixture_protocol, handle_turn_on, turn_on
from tests.device_fixtures import device_iot, has_emeter_iot, no_emeter_iot
from tests.fakeprotocol_iot import FakeIotProtocol

HOMEKIT = "smartlife.iot.homekit"

TZ_SCHEMA = Schema(
    {"zone_str": str, "dst_offset": int, "index": All(int, Range(min=0)), "tz_str": str}
)


def check_mac(x):
    if re.match("[0-9a-f]{2}([-:])[0-9a-f]{2}(\\1[0-9a-f]{2}){4}$", x.lower()):
        return x
    raise Invalid(x)


SYSINFO_SCHEMA = Schema(
    {
        "active_mode": In(["schedule", "none", "count_down"]),
        "alias": str,
        "dev_name": str,
        "deviceId": str,
        "feature": str,
        "fwId": str,
        "hwId": str,
        "hw_ver": str,
        "icon_hash": str,
        "led_off": Boolean,
        "latitude": Any(All(float, Range(min=-90, max=90)), 0, None),
        "latitude_i": Any(
            All(int, Range(min=-900000, max=900000)),
            All(float, Range(min=-900000, max=900000)),
            0,
            None,
        ),
        "longitude": Any(All(float, Range(min=-180, max=180)), 0, None),
        "longitude_i": Any(
            All(int, Range(min=-18000000, max=18000000)),
            All(float, Range(min=-18000000, max=18000000)),
            0,
            None,
        ),
        "mac": check_mac,
        "model": str,
        "oemId": str,
        "on_time": int,
        "relay_state": int,
        "rssi": Any(int, None),  # rssi can also be positive, see #54
        "sw_ver": str,
        "type": str,
        "mic_type": str,
        "updating": Boolean,
        # these are available on hs220
        "brightness": int,
        "preferred_state": [
            {"brightness": All(int, Range(min=0, max=100)), "index": int}
        ],
        "next_action": {"type": int},
        "child_num": Optional(Any(None, int)),
        "children": Optional(list),
    },
    extra=REMOVE_EXTRA,
)


@device_iot
async def test_state_info(dev: IotDevice) -> None:
    assert isinstance(dev.state_information, dict)


@pytest.mark.requires_dummy
@device_iot
async def test_invalid_connection(mocker: MockerFixture, dev: IotDevice) -> None:
    mocker.patch.object(FakeIotProtocol, "query", side_effect=KasaException)
    with pytest.raises(KasaException):
        await dev.update()


@has_emeter_iot
async def test_initial_update_emeter(dev: IotDevice, mocker: MockerFixture) -> None:
    """Test that the initial update performs second query if emeter is available."""
    dev._last_update = {}
    dev._legacy_features = set()
    spy = mocker.spy(dev.protocol, "query")
    await dev.update()
    # Devices with small buffers may require 3 queries
    expected_queries = 2 if dev.max_device_response_size > 4096 else 3
    assert spy.call_count == expected_queries + len(dev.children)


@no_emeter_iot
async def test_initial_update_no_emeter(dev: IotDevice, mocker: MockerFixture) -> None:
    """Test that the initial update performs second query if emeter is available."""
    dev._last_update = {}
    dev._legacy_features = set()
    spy = mocker.spy(dev.protocol, "query")
    await dev.update()
    # child calls will happen if a child has a module with a query (e.g. schedule)
    child_calls = 0
    for child in dev.children:
        for module in child.modules.values():
            if module.query():
                child_calls += 1
                break
    # 2 parent are necessary as some devices crash on unexpected modules
    # See #105, #120, #161
    assert spy.call_count == 2 + child_calls


@device_iot
async def test_query_helper(dev: IotDevice) -> None:
    with pytest.raises(KasaException):
        await dev._query_helper("test", "testcmd", {})
    # TODO check for unwrapping?


@device_iot
@turn_on
async def test_state(dev: IotDevice, turn_on: bool) -> None:
    orig_state = dev.is_on
    await handle_turn_on(dev, turn_on)
    await dev.update()
    if orig_state:
        await dev.turn_off()
        await dev.update()
        assert not dev.is_on
        assert dev.is_off

        await dev.turn_on()
        await dev.update()
        assert dev.is_on
        assert not dev.is_off
    else:
        await dev.turn_on()
        await dev.update()
        assert dev.is_on
        assert not dev.is_off

        await dev.turn_off()
        await dev.update()
        assert not dev.is_on
        assert dev.is_off


@device_iot
@turn_on
async def test_on_since(dev: IotDevice, turn_on: bool) -> None:
    await handle_turn_on(dev, turn_on)
    orig_state = dev.is_on
    if "on_time" not in dev.sys_info and dev.device_type is not DeviceType.Strip:
        assert dev.on_since is None
    elif orig_state:
        assert isinstance(dev.on_since, datetime)
    else:
        assert dev.on_since is None


@device_iot
async def test_time(dev: IotDevice) -> None:
    assert isinstance(dev.modules[Module.Time].time, datetime)


@device_iot
async def test_add_module_keeps_first(dev: IotDevice) -> None:
    time_module = dev._modules[Module.Time]
    dev.add_module(Module.Time, Time(dev, "time"))
    assert dev._modules[Module.Time] is time_module


@device_iot
async def test_timezone(dev: IotDevice) -> None:
    TZ_SCHEMA(await dev.modules[Module.Time].get_timezone())


@device_iot
async def test_hw_info(dev: IotDevice) -> None:
    SYSINFO_SCHEMA(dev.hw_info)


@device_iot
async def test_location(dev: IotDevice) -> None:
    SYSINFO_SCHEMA(dev.location)


@device_iot
async def test_rssi(dev: IotDevice) -> None:
    SYSINFO_SCHEMA({"rssi": dev.rssi})  # wrapping for vol


@device_iot
async def test_mac(dev: IotDevice) -> None:
    SYSINFO_SCHEMA({"mac": dev.mac})  # wrapping for val


@device_iot
async def test_representation(dev: IotDevice) -> None:
    pattern = re.compile(r"<DeviceType\..+ at .+? - .*? \(.+?\)>")
    assert pattern.match(str(dev))


@device_iot
async def test_children(dev: IotDevice) -> None:
    """Make sure that children property is exposed by every device."""
    if dev.device_type is DeviceType.Strip:
        assert len(dev.children) > 0
    else:
        assert len(dev.children) == 0


@device_iot
async def test_modules_preserved(dev: IotDevice) -> None:
    """Make modules that are not being updated are preserved between updates."""
    dev._last_update["some_module_not_being_updated"] = "should_be_kept"
    await dev.update()
    assert dev._last_update["some_module_not_being_updated"] == "should_be_kept"


@device_iot
async def test_internal_state(dev: IotDevice) -> None:
    """Make sure the internal state returns the last update results."""
    assert dev.internal_state == dev._last_update


@device_iot
async def test_features(dev: IotDevice) -> None:
    """Make sure features is always accessible."""
    sysinfo = dev._last_update["system"]["get_sysinfo"]
    if "feature" in sysinfo:
        assert dev._legacy_features == set(sysinfo["feature"].split(":"))
    else:
        assert dev._legacy_features == set()


@device_iot
async def test_max_device_response_size(dev: IotDevice) -> None:
    """Make sure every device return has a set max response size."""
    assert dev.max_device_response_size > 0


@device_iot
async def test_estimated_response_sizes(dev: IotDevice) -> None:
    """Make sure every module has an estimated response size set."""
    for mod in dev.modules.values():
        assert mod.estimated_query_response_size > 0


@device_iot
async def test_modules_not_supported(dev: IotDevice) -> None:
    """Test that unsupported modules do not break the device."""
    for module in dev.modules.values():
        assert module.is_supported is not None
    await dev.update()
    for module in dev.modules.values():
        assert module.is_supported is not None


async def test_get_modules() -> None:
    """Test getting modules for child and parent modules."""
    dummy_device = await get_device_for_fixture_protocol(
        "HS100(US)_2.0_1.5.6.json", "IOT"
    )
    from kasa.iot.modules import Cloud

    # Modules on device
    module = dummy_device.modules.get("cloud")
    assert module
    assert module.device == dummy_device
    assert isinstance(module, Cloud)

    module = dummy_device.modules.get(Module.IotCloud)
    assert module
    assert module.device == dummy_device
    assert isinstance(module, Cloud)

    # Invalid modules
    module = dummy_device.modules.get("DummyModule")
    assert module is None

    module = dummy_device.modules.get(Module.Cloud)
    assert module is None


def test_merge_dict() -> None:
    """Test the recursive dict merge."""
    dest: dict = {"a": 1, "b": {"c": 2, "d": 3}}
    source: dict = {"b": {"c": 4, "e": 5}}
    assert _merge_dict(dest, source) == {"a": 1, "b": {"c": 4, "d": 3, "e": 5}}

    dest = {"smartlife.iot.common.emeter": {"get_realtime": None}}
    source = {
        "smartlife.iot.common.emeter": {"get_daystat": {"month": 8, "year": 2024}}
    }
    assert _merge_dict(dest, source) == {
        "smartlife.iot.common.emeter": {
            "get_realtime": None,
            "get_daystat": {"month": 8, "year": 2024},
        }
    }


@pytest.mark.requires_dummy
@device_iot
async def test_update_does_not_query_homekit(dev, mocker: MockerFixture) -> None:
    spy = mocker.spy(dev.protocol, "query")
    await dev.update()
    assert not [call for call in spy.call_args_list if HOMEKIT in call.args[0]]


@pytest.mark.requires_dummy
@pytest.mark.parametrize(
    ("fixture", "supported"),
    [("EP25(US)_1.0_1.0.14.json", True), ("HS100(US)_2.0_1.5.6.json", False)],
)
async def test_supports_module(
    mocker: MockerFixture, fixture: str, supported: bool
) -> None:
    dev = await get_device_for_fixture_protocol(fixture, "IOT")
    spy = mocker.spy(dev.protocol, "query")

    assert await dev.supports_module(Module.IotHomeKit) is supported

    # The answer is remembered, so the second call does not query the device
    assert await dev.supports_module(Module.IotHomeKit) is supported
    assert spy.call_count == 1


@pytest.mark.requires_dummy
async def test_timeout_is_not_supported_and_not_remembered(
    mocker: MockerFixture,
) -> None:
    dev = await get_device_for_fixture_protocol("EP25(US)_1.0_1.0.14.json", "IOT")
    query = dev.protocol.query

    mocker.patch.object(dev.protocol, "query", side_effect=TimeoutError("timeout"))
    assert await dev.supports_module(Module.IotHomeKit) is False

    mocker.patch.object(dev.protocol, "query", side_effect=query)
    assert await dev.supports_module(Module.IotHomeKit) is True


@pytest.mark.requires_dummy
async def test_unsupported_answer_is_remembered(mocker: MockerFixture) -> None:
    dev = await get_device_for_fixture_protocol("HS100(US)_2.0_1.5.6.json", "IOT")
    query = mocker.patch.object(
        dev.protocol,
        "query",
        return_value={HOMEKIT: {"err_code": -1, "err_msg": "module not support"}},
    )

    assert await dev.supports_module(Module.IotHomeKit) is False
    assert await dev.supports_module(Module.IotHomeKit) is False
    assert query.call_count == 1


@pytest.mark.requires_dummy
async def test_other_errors_propagate(mocker: MockerFixture) -> None:
    dev = await get_device_for_fixture_protocol("EP25(US)_1.0_1.0.14.json", "IOT")
    mocker.patch.object(dev.protocol, "query", side_effect=AuthenticationError("auth"))

    with pytest.raises(AuthenticationError):
        await dev.supports_module(Module.IotHomeKit)


@device_iot
async def test_update_module_update_delays(
    dev: IotDevice, freezer: FrozenDateTimeFactory
) -> None:
    """Test that modules with a minimum update interval are queried that often."""
    await dev.update()
    devices = [dev, *dev.children]
    first_update_time = time.monotonic()

    # Modules missing from a fixture have no data to keep, so they are always queried
    def with_data(device):
        return [
            module
            for module in device.modules.values()
            if module.is_supported and module._module in device._last_update
        ]

    for device in devices:
        for module in with_data(device):
            assert module._last_update_time == first_update_time

    seconds = 0
    tick = 30
    while seconds <= 180:
        seconds += tick
        freezer.tick(tick)

        now = time.monotonic()
        await dev.update()
        for device in devices:
            for module in with_data(device):
                mod_delay = module.MINIMUM_UPDATE_INTERVAL_SECS
                expected_update_time = (
                    now if mod_delay == 0 else now - (seconds % mod_delay)
                )
                assert module._last_update_time == expected_update_time, (
                    f"Expected update time {expected_update_time} after {seconds} "
                    f"seconds for {module} with delay {mod_delay}, "
                    f"got {module._last_update_time}"
                )


@device_iot
async def test_update_skips_recently_updated_modules(
    dev: IotDevice, mocker: MockerFixture, freezer: FrozenDateTimeFactory
) -> None:
    """Test that an update leaves out the modules updated recently, keeping their data."""
    await dev.update()
    slow = [
        module
        for device in [dev, *dev.children]
        for module in device.modules.values()
        if module.MINIMUM_UPDATE_INTERVAL_SECS
        and module.is_supported
        and module._module in device._last_update
    ]
    if not slow:
        pytest.skip("Device has no modules with a minimum update interval")
    data_before = {module: module.data for module in slow}

    query = mocker.spy(dev.protocol, "query")
    freezer.tick(1)
    await dev.update()
    sent = {key for call in query.call_args_list for key in call.args[0]}
    for module in slow:
        assert not (set(module.query()) - {"context"}) & sent, module
        assert module.data == data_before[module]

    query.reset_mock()
    freezer.tick(60)
    await dev.update()
    sent = {key for call in query.call_args_list for key in call.args[0]}
    for module in slow:
        assert set(module.query()) - {"context"} <= sent, module
