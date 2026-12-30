"""Module for cli commands onboarding devices over Bluetooth LE."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncclick as click

from kasa.ble import SERVICE_UUID, BleAdvertisement, BleSetupSession, connect
from kasa.ble.gatt import INSTALL_HINT
from kasa.ble.srp import auth_hash

from .common import echo, error

_STATUS_POLL_INTERVAL = 2.0


def _require_bleak() -> None:
    try:
        import bleak  # noqa: F401
    except ImportError:
        error(INSTALL_HINT)


@click.group()
@click.option(
    "--address",
    envvar="KASA_BLE_ADDRESS",
    help="Bluetooth address of the device, as shown by `kasa ble discover`. "
    "On macOS, this is a UUID assigned by the system.",
)
@click.option(
    "--ble-timeout",
    default=20.0,
    show_default=True,
    help="Timeout for Bluetooth scanning and connecting.",
)
@click.pass_context
def ble(ctx: click.Context, address: str | None, ble_timeout: float) -> None:
    """Commands to reach devices over Bluetooth.

    Unconfigured devices need nothing else. Devices bound to a TP-Link account
    need that account's --username and --password.
    """
    parent = ctx.parent.params if ctx.parent else {}
    username, password = parent.get("username"), parent.get("password")
    if bool(username) != bool(password):
        raise click.UsageError(
            "Using authentication requires both --username and --password"
        )
    ctx.obj = {
        "address": address,
        "timeout": ble_timeout,
        "auth_hash": auth_hash(username, password) if username and password else None,
    }


async def _is_bound(address: str, timeout: float) -> bool | None:
    """Return the bound flag the device advertises, or None if it was not seen."""
    from bleak import BleakScanner

    found: list[bytes] = []

    def _match(device: Any, adv: Any) -> bool:
        data = adv.service_data.get(SERVICE_UUID)
        if device.address.upper() != address.upper() or data is None:
            return False
        found.append(data)
        return True

    await BleakScanner.find_device_by_filter(_match, timeout=timeout)
    if not found:
        return None
    return BleAdvertisement.from_service_data(found[0]).is_bound


@asynccontextmanager
async def _connect(ctx: click.Context) -> AsyncIterator[BleSetupSession]:
    """Log in with the account credentials if the device is bound to an account.

    Account credentials are often exported for the Wi-Fi commands. A device
    that is not bound to an account only accepts the setup login, and instead
    of rejecting the account login it stops answering, so the advertisement
    decides which login to use.
    """
    _require_bleak()
    address = ctx.obj["address"]
    if not address:
        raise click.UsageError("This command needs --address")
    timeout, account = ctx.obj["timeout"], ctx.obj["auth_hash"]
    if account is not None and await _is_bound(address, timeout) is False:
        echo("The device is not bound to an account, using the setup login..")
        account = None
    async with connect(address, timeout=timeout, auth_hash=account) as session:
        yield session


@ble.command()
@click.pass_context
async def discover(ctx: click.Context) -> list[dict]:
    """List nearby devices offering Bluetooth setup, including unsupported ones."""
    _require_bleak()
    from bleak import BleakScanner

    echo("Scanning for Bluetooth devices..")
    # Bulbs only send service data and do not list the service UUID, so a
    # service_uuids scan filter would drop them.
    found = await BleakScanner.discover(timeout=ctx.obj["timeout"], return_adv=True)
    devices = []
    for device, adv in found.values():
        data = adv.service_data.get(SERVICE_UUID)
        if data is None:
            if SERVICE_UUID not in adv.service_uuids:
                continue
            # Without service data, nothing is known about the device's state.
            echo(
                f"{adv.local_name or device.name or '?'} ({device.address}) "
                f"rssi={adv.rssi} no setup data supported=False"
            )
            devices.append(
                {
                    "name": adv.local_name or device.name,
                    "address": device.address,
                    "rssi": adv.rssi,
                    "protocol_version": None,
                    "product_type": None,
                    "bound": None,
                    "needs_wifi": None,
                    "supported": False,
                }
            )
            continue
        info = BleAdvertisement.from_service_data(data)
        echo(
            f"{adv.local_name or device.name or '?'} ({device.address}) "
            f"rssi={adv.rssi} protocol={info.protocol_version} "
            f"bound={info.is_bound} needs_wifi={info.needs_wifi} (unverified) "
            f"supported={info.uses_srp_login}"
        )
        devices.append(
            {
                "name": adv.local_name or device.name,
                "address": device.address,
                "rssi": adv.rssi,
                "protocol_version": info.protocol_version,
                "product_type": info.product_type,
                "bound": info.is_bound,
                "needs_wifi": info.needs_wifi,
                "supported": info.uses_srp_login,
            }
        )
    echo(f"Found {len(devices)} devices.")
    return devices


@ble.command()
@click.pass_context
async def info(ctx: click.Context) -> dict:
    """Show the device info of an unconfigured device."""
    async with _connect(ctx) as session:
        device_info = await session.get_device_info()
    for key, value in device_info.items():
        echo(f"{key}: {value}")
    return device_info


@ble.command()
@click.pass_context
async def scan(ctx: click.Context) -> list[dict]:
    """Show the Wi-Fi networks the device can see."""
    async with _connect(ctx) as session:
        networks = await session.wifi_scan()
    for network in networks:
        echo(f"\t{network.ssid} ({network.key_type}, signal {network.signal_level})")
    return [
        {
            "ssid": network.ssid,
            "key_type": network.key_type,
            "signal_level": network.signal_level,
        }
        for network in networks
    ]


@ble.command()
@click.argument("ssid")
@click.option(
    "--keytype",
    default=None,
    help="Key type, e.g. wpa2_psk. Taken from a scan when not given.",
)
@click.option(
    "--password",
    prompt=True,
    hide_input=True,
    default="",
    show_default=False,
    help="Leave empty for an open network.",
)
@click.pass_context
async def join(
    ctx: click.Context, ssid: str, keytype: str | None, password: str
) -> dict:
    """Send Wi-Fi credentials to an unconfigured device."""
    async with _connect(ctx) as session:
        if keytype is None:
            networks = {net.ssid: net for net in await session.wifi_scan()}
            if ssid not in networks or networks[ssid].key_type is None:
                error(f"The device cannot see {ssid}; pass --keytype to join anyway")
            keytype = str(networks[ssid].key_type)
        echo(f"Asking the device to connect to {ssid}..")
        await session.wifi_join(ssid, password, keytype)
        status = await session.wait_for_wifi(interval=_STATUS_POLL_INTERVAL)
        device_info = await session.get_device_info()
    address = device_info.get("ip") or "unknown"
    echo(f"Connected to {ssid}, the device has the address {address}")
    return status


@ble.command()
@click.option(
    "--delay", default=1, show_default=True, help="Seconds before restarting."
)
@click.pass_context
async def reboot(ctx: click.Context, delay: int) -> None:
    """Restart a device over Bluetooth, e.g. when its Wi-Fi does not respond."""
    async with _connect(ctx) as session:
        await session.reboot(delay)
    echo(f"The device restarts in {delay} seconds.")
