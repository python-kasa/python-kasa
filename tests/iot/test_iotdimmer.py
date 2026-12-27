import pytest
from pytest_mock import MockerFixture

from kasa import DeviceType, KasaException, LightState, Module
from kasa.iot import IotDimmer
from tests.conftest import dimmer_iot, handle_turn_on, turn_on
from tests.device_fixtures import get_device_for_fixture, parametrize
from tests.fixtureinfo import FixtureInfo


@dimmer_iot
async def test_set_brightness(dev: IotDimmer) -> None:
    light = dev.modules.get(Module.Light)
    assert light
    await handle_turn_on(dev, False)
    await dev.update()
    assert dev.is_on is False

    await light.set_brightness(99)
    await dev.update()
    assert light.brightness == 99
    assert dev.is_on is True

    await light.set_brightness(0)
    await dev.update()
    assert light.brightness == 99
    assert dev.is_on is False


@dimmer_iot
@turn_on
async def test_set_brightness_transition(
    dev: IotDimmer, turn_on: bool, mocker: MockerFixture
) -> None:
    light = dev.modules.get(Module.Light)
    assert light
    await handle_turn_on(dev, turn_on)
    query_helper = mocker.spy(IotDimmer, "_query_helper")

    await light.set_brightness(99, transition=1000)
    query_helper.assert_called_with(
        mocker.ANY,
        "smartlife.iot.dimmer",
        "set_dimmer_transition",
        {"brightness": 99, "duration": 1000},
    )
    await dev.update()
    assert light.brightness == 99
    assert dev.is_on

    await light.set_brightness(0, transition=1000)
    await dev.update()
    assert dev.is_on is False


@dimmer_iot
async def test_set_brightness_invalid(dev: IotDimmer) -> None:
    light = dev.modules.get(Module.Light)
    assert light
    for invalid_brightness in [-1, 101]:
        with pytest.raises(ValueError, match="Invalid brightness"):
            await light.set_brightness(invalid_brightness)

    for invalid_type in [0.5, "foo"]:
        with pytest.raises(TypeError, match="Brightness must be an integer"):
            await light.set_brightness(invalid_type)


@dimmer_iot
async def test_set_brightness_invalid_transition(dev: IotDimmer) -> None:
    light = dev.modules.get(Module.Light)
    assert light
    for invalid_transition in [-1]:
        with pytest.raises(ValueError, match="Transition value .+? is not valid."):
            await light.set_brightness(1, transition=invalid_transition)
    for invalid_type in [0.5, "foo"]:
        with pytest.raises(TypeError, match="Transition must be integer"):
            await light.set_brightness(1, transition=invalid_type)


@dimmer_iot
async def test_turn_on_transition(dev: IotDimmer, mocker: MockerFixture) -> None:
    light = dev.modules.get(Module.Light)
    assert light
    query_helper = mocker.spy(IotDimmer, "_query_helper")
    original_brightness = light.brightness

    await dev.turn_on(transition=1000)
    query_helper.assert_called_with(
        mocker.ANY,
        "smartlife.iot.dimmer",
        "set_dimmer_transition",
        {"brightness": original_brightness, "duration": 1000},
    )
    await dev.update()
    assert dev.is_on
    assert light.brightness == original_brightness


@dimmer_iot
async def test_turn_off_transition(dev: IotDimmer, mocker: MockerFixture) -> None:
    light = dev.modules.get(Module.Light)
    assert light
    await handle_turn_on(dev, True)
    query_helper = mocker.spy(IotDimmer, "_query_helper")
    original_brightness = light.brightness

    await dev.turn_off(transition=1000)
    await dev.update()

    assert dev.is_off
    assert light.brightness == original_brightness
    query_helper.assert_called_with(
        mocker.ANY,
        "smartlife.iot.dimmer",
        "set_dimmer_transition",
        {"brightness": 0, "duration": 1000},
    )


@dimmer_iot
@turn_on
async def test_set_dimmer_transition(
    dev: IotDimmer, turn_on: bool, mocker: MockerFixture
) -> None:
    light = dev.modules.get(Module.Light)
    assert light
    await handle_turn_on(dev, turn_on)
    query_helper = mocker.spy(IotDimmer, "_query_helper")

    await dev.set_dimmer_transition(99, 1000)
    query_helper.assert_called_with(
        mocker.ANY,
        "smartlife.iot.dimmer",
        "set_dimmer_transition",
        {"brightness": 99, "duration": 1000},
    )
    await dev.update()
    assert dev.is_on
    assert light.brightness == 99


@dimmer_iot
@turn_on
async def test_set_dimmer_transition_to_off(
    dev: IotDimmer, turn_on: bool, mocker: MockerFixture
) -> None:
    light = dev.modules.get(Module.Light)
    assert light
    await handle_turn_on(dev, turn_on)
    original_brightness = light.brightness
    query_helper = mocker.spy(IotDimmer, "_query_helper")

    await dev.set_dimmer_transition(0, 1000)
    await dev.update()

    assert dev.is_off
    assert light.brightness == original_brightness
    query_helper.assert_called_with(
        mocker.ANY,
        "smartlife.iot.dimmer",
        "set_dimmer_transition",
        {"brightness": 0, "duration": 1000},
    )


@dimmer_iot
async def test_set_dimmer_transition_invalid_brightness(dev: IotDimmer) -> None:
    for invalid_brightness in [-1, 101]:
        with pytest.raises(ValueError, match="Invalid brightness value: "):
            await dev.set_dimmer_transition(invalid_brightness, 1000)

    for invalid_type in [0.5, "foo"]:
        with pytest.raises(TypeError, match="Transition must be integer"):
            await dev.set_dimmer_transition(1, invalid_type)  # type: ignore[arg-type]


@dimmer_iot
async def test_set_dimmer_transition_invalid_transition(dev: IotDimmer) -> None:
    for invalid_transition in [-1]:
        with pytest.raises(ValueError, match="Transition value .+? is not valid."):
            await dev.set_dimmer_transition(1, transition=invalid_transition)
    for invalid_type in [0.5, "foo"]:
        with pytest.raises(TypeError, match="Transition must be integer"):
            await dev.set_dimmer_transition(1, transition=invalid_type)  # type: ignore[arg-type]


@dimmer_iot
def test_device_type_dimmer(dev: IotDimmer) -> None:
    assert dev.device_type == DeviceType.Dimmer


@dimmer_iot
async def test_dimmer_light_presets(dev: IotDimmer) -> None:
    """Select a brightness preset without rewriting the stored presets."""
    presets = dev.modules[Module.LightPreset]
    feature = dev.features["light_preset"]
    states = dev.sys_info["preferred_state"]
    assert [p.brightness for p in presets.preset_states_list] == [
        state["brightness"] for state in states
    ]

    await feature.set_value("Light preset 2")
    await dev.update()
    assert dev.modules[Module.Light].brightness == states[1]["brightness"]
    assert feature.value == "Light preset 2"

    assert not presets.has_save_preset
    with pytest.raises(KasaException, match="saving presets"):
        await presets.save_preset("Light preset 2", LightState(brightness=42))


@parametrize("KP405", model_filter={"KP405"}, fixture_name="fixture_info")
async def test_dimmer_without_presets(fixture_info: FixtureInfo) -> None:
    """Do not expose a selector when the dimmer reports no presets."""
    del fixture_info.data["system"]["get_sysinfo"]["preferred_state"]
    dev = await get_device_for_fixture(fixture_info)
    assert Module.LightPreset not in dev.modules
    assert "light_preset" not in dev.features
