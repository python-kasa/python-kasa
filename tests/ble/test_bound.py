"""Devices bound to a TP-Link account, and restarting over Bluetooth."""

import pytest
from asyncclick.testing import CliRunner

from kasa.ble import BleSetupSession
from kasa.ble.srp import auth_hash, derive_password
from kasa.cli.main import cli
from kasa.exceptions import AuthenticationError

from .fakedevice import FakeDevice

ACCOUNT = ("user@example.com", "secret")


def test_auth_hash_is_klap_local_auth_hash():
    """The login secret of a bound device is the KLAP v2 local auth hash."""
    from kasa.credentials import Credentials
    from kasa.transports.klaptransport import KlapTransportV2

    expected = KlapTransportV2.generate_auth_hash(Credentials(*ACCOUNT))
    assert auth_hash(*ACCOUNT) == expected
    assert auth_hash(*ACCOUNT) == derive_password(*ACCOUNT)


async def test_bound_device_logs_in_with_account_secret():
    """Verified on an app-paired L430C (fw 1.0.4) with its stored hash."""
    device = FakeDevice(auth_hash=auth_hash(*ACCOUNT))
    session = BleSetupSession(device, auth_hash=auth_hash(*ACCOUNT))
    await session.login()
    assert (await session.get_device_info())["model"] == "L430C"


async def test_bound_device_rejects_setup_login():
    device = FakeDevice(auth_hash=auth_hash(*ACCOUNT))
    with pytest.raises(AuthenticationError):
        await BleSetupSession(device).login()


async def test_reboot():
    device = FakeDevice()
    session = BleSetupSession(device)
    await session.login()
    await session.reboot(5)
    assert device.rebooted == {"delay": 5}


@pytest.fixture
def connect_calls(mocker):
    """Replace the Bluetooth connection and record how it was opened."""
    calls = []
    device = FakeDevice(auth_hash=auth_hash(*ACCOUNT))

    class _Connect:
        def __init__(self, address, *, timeout, auth_hash):
            calls.append({"address": address, "auth_hash": auth_hash})
            self._auth_hash = auth_hash

        async def __aenter__(self):
            session = BleSetupSession(device, auth_hash=self._auth_hash)
            await session.login()
            return session

        async def __aexit__(self, *exc):
            return False

    mocker.patch("kasa.cli.ble._require_bleak")
    mocker.patch("kasa.cli.ble.connect", _Connect)
    # The device advertises that it is bound; no Bluetooth scan in tests.
    mocker.patch("kasa.cli.ble._is_bound", return_value=True)
    return calls, device


async def test_cli_reboot_with_account(connect_calls):
    calls, device = connect_calls
    res = await CliRunner().invoke(
        cli,
        [
            "--username",
            ACCOUNT[0],
            "--password",
            ACCOUNT[1],
            "ble",
            "--address",
            "AA:BB:CC:DD:EE:FF",
            "reboot",
            "--delay",
            "3",
        ],
    )
    assert res.exit_code == 0, res.output
    assert calls == [{"address": "AA:BB:CC:DD:EE:FF", "auth_hash": auth_hash(*ACCOUNT)}]
    assert device.rebooted == {"delay": 3}


async def test_cli_without_account_uses_setup_login(connect_calls):
    calls, _ = connect_calls
    await CliRunner().invoke(cli, ["ble", "--address", "AA:BB:CC:DD:EE:FF", "info"])
    assert calls[0]["auth_hash"] is None
