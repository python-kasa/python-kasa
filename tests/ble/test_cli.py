from types import SimpleNamespace

import pytest
from asyncclick.testing import CliRunner

from kasa.ble import SERVICE_UUID, BleSetupSession
from kasa.ble.srp import auth_hash
from kasa.cli.main import cli
from kasa.exceptions import UnsupportedDeviceError

from .fakedevice import FakeDevice


@pytest.fixture
def fake_connect(mocker):
    """Replace the Bluetooth connection; works without bleak installed."""
    device = FakeDevice()
    device.logins = []

    class _Connect:
        def __init__(self, auth_hash):
            self.auth_hash = auth_hash

        async def __aenter__(self):
            device.logins.append(self.auth_hash)
            session = BleSetupSession(device, auth_hash=self.auth_hash)
            await session.login()
            return session

        async def __aexit__(self, *exc):
            return False

    mocker.patch("kasa.cli.ble._require_bleak")
    mocker.patch(
        "kasa.cli.ble.connect",
        side_effect=lambda _address, *, timeout, auth_hash=None: _Connect(auth_hash),
    )
    mocker.patch("kasa.cli.ble._STATUS_POLL_INTERVAL", 0)
    device.bound = mocker.patch("kasa.cli.ble._is_bound", return_value=False)
    return device


@pytest.mark.parametrize(
    ("bound", "expected"),
    [(False, None), (True, "account"), (None, "account")],
    ids=["unbound", "bound", "not-seen"],
)
async def test_account_credentials_only_for_bound_devices(
    fake_connect, bound, expected
):
    """Regression: exported account credentials locked out unbound devices.

    An unbound device does not reject the account login but stops answering,
    so the advertisement decides; a device not seen gets the account login.
    """
    fake_connect.bound.return_value = bound
    res = await CliRunner().invoke(
        cli,
        [
            "--username",
            "user",
            "--password",
            "pass",
            "ble",
            "--address",
            "AA:BB",
            "info",
        ],
    )
    account = auth_hash("user", "pass")
    assert fake_connect.logins == [account if expected else None]
    if expected is None:
        assert res.exit_code == 0, res.output
        assert "using the setup login" in res.output


async def test_no_scan_without_account(fake_connect):
    res = await CliRunner().invoke(cli, ["ble", "--address", "AA:BB", "info"])
    assert res.exit_code == 0, res.output
    fake_connect.bound.assert_not_called()


async def test_lone_username_is_an_error(fake_connect):
    res = await CliRunner().invoke(
        cli, ["--username", "user", "ble", "--address", "AA:BB", "info"]
    )
    assert res.exit_code != 0
    assert "both --username and --password" in res.output
    assert fake_connect.logins == []


async def test_info(fake_connect):
    res = await CliRunner().invoke(cli, ["ble", "--address", "AA:BB", "info"])
    assert res.exit_code == 0, res.output
    assert "model: L430C" in res.output


async def test_join_uses_scanned_keytype(fake_connect):
    res = await CliRunner().invoke(
        cli, ["ble", "--address", "AA:BB", "join", "HomeWiFi", "--password", "secret"]
    )
    assert res.exit_code == 0, res.output
    assert fake_connect.wifi["key_type"] == "wpa2_psk"
    assert "Connected to HomeWiFi, the device has the address 0.0.0.0" in res.output


async def test_join_unknown_network(fake_connect):
    res = await CliRunner().invoke(
        cli, ["ble", "--address", "AA:BB", "join", "Nowhere", "--password", "x"]
    )
    assert res.exit_code != 0
    assert "cannot see Nowhere" in res.output
    assert fake_connect.wifi is None


async def test_needs_address(fake_connect):
    res = await CliRunner().invoke(cli, ["ble", "info"])
    assert res.exit_code != 0
    assert "--address" in res.output


async def test_help_works_without_bleak(mocker):
    mocker.patch.dict("sys.modules", {"bleak": None})
    res = await CliRunner().invoke(cli, ["ble", "info", "--help"])
    assert res.exit_code == 0, res.output


async def test_install_hint_without_bleak(mocker):
    """Regression: the hint lost the name of the extra to markup stripping."""
    mocker.patch.dict("sys.modules", {"bleak": None})
    res = await CliRunner().invoke(cli, ["ble", "--address", "AA:BB", "info"])
    assert res.exit_code != 0
    assert "install the ble extra of python-kasa" in res.output


async def test_discover_finds_service_data_only_devices(mocker):
    """Devices send service data without listing the service UUID."""
    pytest.importorskip("bleak")
    device = SimpleNamespace(address="02:00:00:00:10:45", name=None)
    adv = SimpleNamespace(
        local_name="L430C_1043",
        rssi=-60,
        service_uuids=[],
        service_data={SERVICE_UUID: bytes.fromhex("010902000123456789abcdef010180")},
    )
    other = SimpleNamespace(
        local_name="Headphones", rssi=-50, service_uuids=[], service_data={}
    )
    short = SimpleNamespace(
        local_name="Broken",
        rssi=-90,
        service_uuids=[],
        service_data={SERVICE_UUID: b""},
    )
    scan = mocker.patch(
        "bleak.BleakScanner.discover",
        return_value={
            "a": (device, adv),
            "b": (SimpleNamespace(address="X", name=None), other),
            "c": (SimpleNamespace(address="Y", name=None), short),
        },
    )
    res = await CliRunner().invoke(cli, ["--json", "ble", "discover"])
    assert res.exit_code == 0, res.output
    assert "service_uuids" not in scan.call_args.kwargs
    assert '"needs_wifi": true' in res.output
    assert '"supported": true' in res.output
    assert '"address": "Y"' in res.output


async def test_discover_lists_devices_without_service_data(mocker):
    """Regression: devices only listing the service UUID were skipped silently."""
    pytest.importorskip("bleak")
    device = SimpleNamespace(address="02:00:00:00:10:46", name="Plug")
    adv = SimpleNamespace(
        local_name=None, rssi=-60, service_uuids=[SERVICE_UUID], service_data={}
    )
    mocker.patch("bleak.BleakScanner.discover", return_value={"a": (device, adv)})
    res = await CliRunner().invoke(cli, ["--json", "ble", "discover"])
    assert res.exit_code == 0, res.output
    assert '"address": "02:00:00:00:10:46"' in res.output
    assert '"supported": false' in res.output
    assert '"bound": null' in res.output

    res = await CliRunner().invoke(cli, ["ble", "discover"])
    assert res.exit_code == 0, res.output
    assert "Plug (02:00:00:00:10:46)" in res.output
    assert "supported=False" in res.output


async def test_unsupported_login_is_explained(fake_connect):
    """A P100 plug answers the login with TRANSPORT_NOT_AVAILABLE_ERROR."""
    fake_connect.handshake_error = 1002
    res = await CliRunner().invoke(cli, ["ble", "--address", "AA:BB", "info"])
    assert res.exit_code != 0
    assert isinstance(res.exception, SystemExit | UnsupportedDeviceError)
    assert "only bulbs are supported" in res.output


@pytest.mark.parametrize(
    ("status", "expected"),
    [("01", False), ("02", True), (None, None)],
    ids=["unbound", "bound", "not-seen"],
)
async def test_is_bound_reads_the_advertisement(mocker, status, expected):
    """The bound flag comes from the device's advertisement, without connecting."""
    pytest.importorskip("bleak")
    from kasa.cli.ble import _is_bound

    async def _find(match, timeout):
        if status is None:
            return None
        device = SimpleNamespace(address="aa:bb:cc:dd:ee:ff")
        data = bytes.fromhex(f"01{status}02000123456789abcdef010180")
        adv = SimpleNamespace(service_data={SERVICE_UUID: data})
        other = SimpleNamespace(service_data={})
        assert not match(SimpleNamespace(address="11:22:33:44:55:66"), adv)
        assert not match(device, other)
        return device if match(device, adv) else None

    mocker.patch("bleak.BleakScanner.find_device_by_filter", side_effect=_find)
    assert await _is_bound("AA:BB:CC:DD:EE:FF", 1.0) is expected
