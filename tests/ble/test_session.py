import base64
import json
from pathlib import Path

import pytest

from kasa.ble import BleSetupSession, WifiJoinTimeoutError, srp
from kasa.device import WifiNetwork
from kasa.exceptions import (
    AuthenticationError,
    DeviceError,
    KasaException,
    SmartErrorCode,
    _RetryableError,
)
from kasa.exceptions import TimeoutError as KasaTimeoutError

from .fakedevice import FakeDevice

FIXTURE = Path(__file__).parents[1] / "fixtures" / "ble" / "l430c_login.json"


class ReplayLink:
    """Replay a recorded session and check every frame the client sends."""

    def __init__(self, frames: list[dict[str, str]]) -> None:
        self._frames = list(frames)

    async def write_frame(self, payload: bytes) -> None:
        expected = self._frames.pop(0)
        assert json.loads(payload) == json.loads(expected["app"])

    async def read_frame(self) -> bytes:
        return self._frames.pop(0)["device"].encode()


async def test_recorded_session_known_answer():
    """Replay a real L430C login and request.

    With the recorded private value the client must produce the exact proof,
    public value and encrypted request the device accepted, and decrypt the
    device's reply. This pins the SRP formulas, key derivation and nonces.
    """
    fixture = json.loads(FIXTURE.read_text())
    link = ReplayLink(fixture["frames"])
    client = srp.SrpClient(private=int(fixture["private"], 16))
    session = BleSetupSession(link, srp=client)
    await session.login()
    for _ in range(2):  # sequence 0 and 1
        info = await session.query("get_device_info")
        assert info["model"] == "L430C"
        assert info["fw_ver"].startswith("1.0.9")
    assert link._frames == []


@pytest.mark.parametrize("compress", [False, True])
async def test_session_round_trip(compress):
    device = FakeDevice(compress=compress)
    session = BleSetupSession(device)
    await session.login()

    info = await session.get_device_info()
    assert info["model"] == "L430C"
    assert info["nickname"] == "Tapo smart bulb"

    networks = await session.wifi_scan()
    assert networks == [
        WifiNetwork(ssid="HomeWiFi", key_type="wpa2_psk", signal_level=2),
        WifiNetwork(ssid="Guest", key_type="none", signal_level=1),
        WifiNetwork(ssid="Neighbour", key_type="wpa2_psk", signal_level=1),
    ]

    await session.wifi_join("HomeWiFi", "secret", "wpa2_psk")
    assert device.wifi == {
        "ssid": base64.b64encode(b"HomeWiFi").decode(),
        "password": base64.b64encode(b"secret").decode(),
        "key_type": "wpa2_psk",
        "sync": False,
    }
    status = await session.wifi_status()
    assert status["ssid"] == "HomeWiFi"


async def test_open_network_sends_no_password():
    device = FakeDevice()
    session = BleSetupSession(device)
    await session.login()
    await session.wifi_join("Guest", "", "none")
    assert device.wifi is not None
    assert "password" not in device.wifi


async def test_wait_for_wifi_passes_config_ip():
    """Regression: config_ip was treated as a final state."""
    device = FakeDevice()
    session = BleSetupSession(device)
    await session.login()
    status = await session.wait_for_wifi(interval=0)
    assert status["status"] == "connected"
    assert device.status_polls == 3


async def test_wait_for_wifi_timeout():
    device = FakeDevice()
    device.wifi_states = ["idle"]
    session = BleSetupSession(device)
    await session.login()
    with pytest.raises(WifiJoinTimeoutError, match="last status") as exc_info:
        await session.wait_for_wifi(timeout=0.05, interval=0.01)
    # Callers can still catch it as a plain timeout.
    assert isinstance(exc_info.value, KasaTimeoutError)


async def test_late_replies_are_dropped():
    """Regression: a late reply to a timed-out request desynchronised the session."""
    device = FakeDevice()
    session = BleSetupSession(device)
    await session.login()
    await session.get_device_info()
    device.late_replies = True
    assert (await session.get_device_info())["model"] == "L430C"
    assert (await session.wifi_status())["status"] == "connecting"


async def test_query_before_login():
    with pytest.raises(KasaException, match="login"):
        await BleSetupSession(FakeDevice()).query("get_device_info")


async def test_bad_device_proof():
    device = FakeDevice()
    device.bad_proof = True
    with pytest.raises(AuthenticationError, match="proof"):
        await BleSetupSession(device).login()


@pytest.mark.parametrize(
    ("code", "error", "name"),
    [
        (7, _RetryableError, "BUSY"),
        (3, _RetryableError, "BACKOFF"),
        (5, AuthenticationError, "MAX_TRIES"),
        (-1501, AuthenticationError, "LOGIN_ERROR"),
    ],
)
async def test_handshake_errors(code, error, name):
    device = FakeDevice()
    device.handshake_error = code
    with pytest.raises(error, match=f"error {name} \\({code}\\)"):
        await BleSetupSession(device).login()


async def test_busy_device_is_retried_once(mocker):
    """A device reporting it is busy gets a second login after a pause."""
    device = FakeDevice()
    device.handshake_error = 7
    sleep = mocker.patch("kasa.ble.session.asyncio.sleep")

    async def _recover(_delay):
        device.handshake_error = None

    sleep.side_effect = _recover
    session = BleSetupSession(device)
    await session.login()
    sleep.assert_awaited_once()
    assert (await session.get_device_info())["model"] == "L430C"


async def test_session_unusable_after_timeout(mocker):
    """A late reply to a timed-out request must not answer the next one."""
    device = FakeDevice()
    session = BleSetupSession(device)
    await session.login()
    mocker.patch.object(device, "read_frame", side_effect=TimeoutError)
    with pytest.raises(KasaTimeoutError):
        await session.query("get_device_info")
    mocker.stopall()
    with pytest.raises(KasaException, match="unusable after a timeout"):
        await session.query("get_device_info")


@pytest.mark.parametrize("code", [-1008, -1010], ids=["params", "invalid-key"])
async def test_first_login_after_previous_session_is_retried(code):
    """Regression: every second connection to an L430C failed to log in.

    After a session the device rejects the next login once with a parameter
    or public key error; a second login on the same connection succeeds.
    """
    device = FakeDevice()
    device.stale_session = code
    session = BleSetupSession(device)
    await session.login()
    assert (await session.get_device_info())["model"] == "L430C"


async def test_device_error_code():
    session = BleSetupSession(FakeDevice())
    await session.login()
    with pytest.raises(DeviceError) as exc_info:
        await session.query("no_such_method")
    assert exc_info.value.error_code is SmartErrorCode.UNKNOWN_METHOD_ERROR


def _with_result(update):
    def tamper(reply: bytes) -> bytes:
        response = json.loads(reply)
        response["result"].update(update)
        return json.dumps(response).encode()

    return tamper


@pytest.mark.parametrize(
    ("tamper", "match"),
    [
        (lambda reply: b"not json", "invalid JSON"),
        (lambda reply: b"[1, 2]", "Unexpected response"),
        (lambda reply: b'{"error_code": 0}', "without a result"),
        (_with_result({"tag": base64.b64encode(bytes(16)).decode()}), "authentication"),
        (_with_result({"data": "%%%"}), "Malformed"),
        (_with_result({"seq": 99}), "sequence"),
    ],
    ids=["not-json", "not-object", "no-result", "bad-tag", "bad-base64", "future-seq"],
)
async def test_malformed_replies_raise_kasa_exception(tamper, match):
    device = FakeDevice()
    session = BleSetupSession(device)
    await session.login()
    device.tamper = tamper
    with pytest.raises(KasaException, match=match):
        await session.get_device_info()


def test_srp_rejects_out_of_range_public_value():
    for b_pub in (0, srp.N, srp.N + 1, 1 << 3072):
        with pytest.raises(AuthenticationError):
            srp.SrpClient().process_challenge(b"salt", b_pub)
