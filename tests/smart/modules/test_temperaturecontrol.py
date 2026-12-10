import logging
import re

import pytest
from pytest_mock import MockerFixture

from kasa import Module
from kasa.smart import SmartDevice
from kasa.smart.modules.temperaturecontrol import ThermostatState

from ...device_fixtures import parametrize, thermostats_smart

temperature = parametrize(
    "has temperature control",
    component_filter="temperature_control",
    protocol_filter={"SMART.CHILD"},
)


@thermostats_smart
@pytest.mark.parametrize(
    ("feature", "type"),
    [
        ("target_temperature", float),
        ("temperature_offset", int),
    ],
)
async def test_temperature_control_features(
    dev: SmartDevice, feature: str, type: type
) -> None:
    """Test that features are registered and work as expected."""
    temp_module = dev.modules[Module.TemperatureControl]

    prop = getattr(temp_module, feature)
    assert isinstance(prop, type)

    feat = dev.features[feature]
    assert feat.value == prop
    assert isinstance(feat.value, type)

    await feat.set_value(10)
    await dev.update()
    assert feat.value == 10


@thermostats_smart
@pytest.mark.parametrize("enabled", [False, True])
async def test_set_temperature_preserves_state(
    dev: SmartDevice, enabled: bool, mocker: MockerFixture
) -> None:
    """Test that changing the target temperature preserves thermostat state."""
    temp_module = dev.modules[Module.TemperatureControl]

    await temp_module.set_state(enabled)
    await dev.update()
    assert temp_module.state is enabled

    target = (
        temp_module.minimum_target_temperature
        if temp_module.target_temperature == temp_module.maximum_target_temperature
        else temp_module.maximum_target_temperature
    )
    call = mocker.spy(temp_module, "call")
    await temp_module.set_target_temperature(target)
    call.assert_awaited_once_with("set_device_info", {"target_temp": target})
    await dev.update()
    assert temp_module.state is enabled
    if not enabled:
        assert temp_module.mode is ThermostatState.Off
    assert temp_module.target_temperature == target


@thermostats_smart
async def test_set_state(dev: SmartDevice, mocker: MockerFixture) -> None:
    """Test that enabling and disabling heating preserves the target temperature."""
    temp_module = dev.modules[Module.TemperatureControl]
    target = temp_module.target_temperature
    call = mocker.spy(temp_module, "call")

    for enabled in (False, True, False):
        await temp_module.set_state(enabled)
        call.assert_awaited_with(
            "set_device_info", {"frost_protection_on": not enabled}
        )
        await dev.update()
        assert temp_module.state is enabled
        assert temp_module.target_temperature == target
        if not enabled:
            assert temp_module.mode is ThermostatState.Off


@thermostats_smart
async def test_set_temperature_invalid_values(dev: SmartDevice) -> None:
    """Test that out-of-bounds temperature values raise errors."""
    temp_module = dev.modules[Module.TemperatureControl]

    with pytest.raises(
        ValueError, match="Invalid target temperature -1, must be in range"
    ):
        await temp_module.set_target_temperature(-1)

    with pytest.raises(
        ValueError, match="Invalid target temperature 100, must be in range"
    ):
        await temp_module.set_target_temperature(100)


@thermostats_smart
async def test_temperature_offset(dev: SmartDevice) -> None:
    """Test the temperature offset API."""
    temp_module = dev.modules[Module.TemperatureControl]
    with pytest.raises(
        ValueError, match=re.escape("Temperature offset must be [-10, 10]")
    ):
        await temp_module.set_temperature_offset(100)

    with pytest.raises(
        ValueError, match=re.escape("Temperature offset must be [-10, 10]")
    ):
        await temp_module.set_temperature_offset(-100)

    await temp_module.set_temperature_offset(5)
    await dev.update()
    assert temp_module.temperature_offset == 5


@thermostats_smart
@pytest.mark.parametrize(
    ("mode", "states", "frost_protection"),
    [
        pytest.param(ThermostatState.Idle, [], False, id="idle has empty"),
        pytest.param(
            ThermostatState.Off,
            ["anything"],
            True,
            id="any state with frost_protection on means off",
        ),
        pytest.param(
            ThermostatState.Heating,
            ["heating"],
            False,
            id="heating is heating",
        ),
        pytest.param(ThermostatState.Unknown, ["invalid"], False, id="unknown state"),
    ],
)
async def test_thermostat_mode(
    dev: SmartDevice, mode: ThermostatState, states: list[str], frost_protection: bool
) -> None:
    """Test different thermostat modes."""
    temp_module = dev.modules[Module.TemperatureControl]

    temp_module.data["frost_protection_on"] = frost_protection
    temp_module.data["trv_states"] = states

    assert temp_module.state is not frost_protection
    assert temp_module.mode is mode


@thermostats_smart
@pytest.mark.parametrize(
    ("mode", "states", "msg"),
    [
        pytest.param(
            ThermostatState.Heating,
            ["heating", "something else"],
            "Got multiple states",
            id="multiple states",
        ),
        pytest.param(
            ThermostatState.Unknown, ["foobar"], "Got unknown state", id="unknown state"
        ),
    ],
)
@pytest.mark.xdist_group(name="caplog")
async def test_thermostat_mode_warnings(
    dev: SmartDevice,
    mode: ThermostatState,
    states: list[str],
    msg: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test thermostat modes that should log a warning."""
    temp_module = dev.modules[Module.TemperatureControl]
    caplog.set_level(logging.WARNING)

    temp_module.data["trv_states"] = states
    assert temp_module.mode is mode
    assert msg in caplog.text


@thermostats_smart
async def test_thermostat_heating_with_low_battery(dev: SmartDevice) -> None:
    """Test that mode is reported correctly with extra states."""
    temp_module = dev.modules[Module.TemperatureControl]
    temp_module.data["trv_states"] = ["low_battery", "heating"]
    assert temp_module.mode is ThermostatState.Heating


@thermostats_smart
async def test_thermostat_idle_with_low_battery(
    dev: SmartDevice, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that mode is reported correctly with extra states."""
    temp_module = dev.modules[Module.TemperatureControl]
    temp_module.data["trv_states"] = ["low_battery"]
    with caplog.at_level(logging.WARNING):
        assert temp_module.mode is ThermostatState.Idle
    assert not caplog.records
