"""Encrypted request session on top of a BLE onboarding link."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import zlib
from enum import IntEnum, StrEnum
from typing import Any, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ..device import WifiNetwork
from ..exceptions import (
    AuthenticationError,
    DeviceError,
    KasaException,
    SmartErrorCode,
    UnsupportedDeviceError,
    _RetryableError,
)
from ..exceptions import TimeoutError as KasaTimeoutError
from .srp import USERNAME, SrpClient, pad

_LOGGER = logging.getLogger(__name__)

_HANDSHAKE_TIMEOUT = 20.0
_REQUEST_TIMEOUT = 25.0
_TAG_LEN = 16
_KDF_SALT = b"SplitSetupSalt"
_APP_KEY_INFO = b"AppEncryptControl"
_DEVICE_KEY_INFO = b"DutEncryptControl"
_SETUP_LOGIN_TYPE = 0
_COMPRESSION_ZLIB = 1
#: Upper bound for a decompressed response; real ones are a few KiB.
_MAX_RESPONSE_SIZE = 1 << 20
#: Upper bound for scan result pages, as a guard against a looping device.
_MAX_SCAN_PAGES = 32
#: Pause before retrying a login the device refused as busy.
_BUSY_RETRY_DELAY = 2.0

#: Errors raised while decoding data sent by the device.
_DECODE_ERRORS = (
    KeyError,
    TypeError,
    ValueError,
    binascii.Error,
    zlib.error,
    UnicodeDecodeError,
)


class WifiJoinTimeoutError(KasaTimeoutError):
    """The device did not report a Wi-Fi connection in time.

    Unlike a plain :class:`~kasa.exceptions.TimeoutError`, the device kept
    answering; it just did not connect, e.g. because the password was wrong.
    """


class WifiConnectionStatus(StrEnum):
    """States reported by ``get_wifi_conn_status``."""

    IDLE = "idle"
    CONNECTING = "connecting"
    #: Associated with the access point, waiting for an address.
    CONFIG_IP = "config_ip"
    CONNECTED = "connected"


class BleHandshakeErrorCode(IntEnum):
    """Error codes of the login handshake."""

    UNKNOWN = 1
    UNKNOWN_2 = 2
    BACKOFF = 3
    MAX_PEERS = 4
    MAX_TRIES = 5
    UNAVAILABLE = 6
    BUSY = 7


_RETRYABLE_HANDSHAKE_ERRORS = frozenset(
    {
        BleHandshakeErrorCode.BACKOFF,
        BleHandshakeErrorCode.UNAVAILABLE,
        BleHandshakeErrorCode.BUSY,
    }
)


class BleLink(Protocol):
    """Frame-level link to a device, implemented over GATT."""

    async def write_frame(self, payload: bytes) -> None:
        """Send one frame carrying *payload*."""

    async def read_frame(self) -> bytes:
        """Return the payload of the next frame from the device."""


def _b64e(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _b64d(text: str) -> bytes:
    return base64.b64decode(text, validate=True)


def _derive(key: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA512(), length=32, salt=_KDF_SALT, info=info).derive(
        key
    )


def _nonce(seq: int) -> bytes:
    return bytes(4) + seq.to_bytes(8, "big")


def _decode_json(data: bytes) -> dict[str, Any]:
    try:
        decoded = json.loads(data)
    except ValueError as ex:
        raise KasaException(f"Device sent invalid JSON: {data[:64]!r}") from ex
    if not isinstance(decoded, dict):
        raise KasaException(f"Unexpected response from device: {decoded!r}")
    return decoded


def _result(response: dict[str, Any]) -> dict[str, Any]:
    result = response.get("result")
    if not isinstance(result, dict):
        raise KasaException(f"Response without a result: {response}")
    return result


class _StaleLoginError(AuthenticationError):
    """The device rejected the login because of a previous session."""


#: Seen from an L430C on the first login after a previous session; the next
#: login on the same connection succeeds.
_STALE_LOGIN_ERRORS = frozenset(
    {SmartErrorCode.PARAMS_ERROR, SmartErrorCode.INVALID_PUBLIC_KEY_ERROR}
)


def _error_name(code: int) -> str:
    for enum in (BleHandshakeErrorCode, SmartErrorCode):
        if code in enum._value2member_map_:
            return enum(code).name
    return "UNKNOWN"


def _check_login(response: dict[str, Any], state: int) -> dict[str, Any]:
    code = _error_code(response)
    if code == SmartErrorCode.TRANSPORT_NOT_AVAILABLE_ERROR:
        # Reported for a Tapo P100 plug.
        raise UnsupportedDeviceError(
            "The device does not offer the Bluetooth login implemented here, "
            f"only bulbs are supported: {_error_name(code)} ({code})"
        )
    if code:
        error: type[KasaException]
        if code in _RETRYABLE_HANDSHAKE_ERRORS:
            error = _RetryableError
        elif code in _STALE_LOGIN_ERRORS:
            error = _StaleLoginError
        else:
            error = AuthenticationError
        raise error(f"Login failed with error {_error_name(code)} ({code})")
    result = _result(response)
    if result.get("state") != state:
        raise AuthenticationError(f"Unexpected login state: {response}")
    return result


def _error_code(response: dict[str, Any]) -> int:
    code = response.get("error_code", 0)
    if not isinstance(code, int) or isinstance(code, bool):
        raise KasaException(f"Malformed error code in device response: {response}")
    return code


def _check_error(response: dict[str, Any], context: str) -> None:
    code = _error_code(response)
    if code == 0:
        return
    try:
        error_code = SmartErrorCode.from_int(code)
    except ValueError:
        error_code = SmartErrorCode.INTERNAL_UNKNOWN_ERROR
    raise DeviceError(f"{context} failed with error code {code}", error_code=error_code)


class BleSetupSession:
    """Authenticated session with an unconfigured device.

    Create it on top of a connected :class:`BleLink`, call :meth:`login`, then
    use the request helpers.

    The login password is a constant published in the Tapo app, so the login
    does not authenticate the device: anything nearby that answers as the
    device will receive the Wi-Fi credentials passed to :meth:`wifi_join`.
    """

    def __init__(
        self,
        link: BleLink,
        *,
        auth_hash: bytes | None = None,
        srp: SrpClient | None = None,
    ) -> None:
        """Create a session on *link*.

        *auth_hash* is the login secret of a device bound to a TP-Link account:
        SHA256(SHA1(username) || SHA1(password)) of that account, the same as
        the KLAP local authentication hash (see :func:`kasa.ble.srp.auth_hash`).
        Unbound devices use the built-in setup credentials.
        """
        self._link = link
        self._srp = srp or SrpClient(password=auth_hash)
        self._app_cipher: ChaCha20Poly1305 | None = None
        self._device_cipher: ChaCha20Poly1305 | None = None
        self._seq = 0
        self._compress = False
        self._timed_out = False
        self._lock = asyncio.Lock()

    def _check_usable(self) -> None:
        if self._timed_out:
            # A late reply to the timed-out request would be read as the reply
            # to the next one, as replies without a sequence cannot be matched.
            raise KasaException("BLE session is unusable after a timeout")

    async def _exchange(self, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        self._check_usable()
        try:
            async with asyncio.timeout(timeout):
                await self._link.write_frame(
                    json.dumps(body, separators=(",", ":")).encode()
                )
                return _decode_json(await self._link.read_frame())
        except TimeoutError as ex:
            self._timed_out = True
            raise KasaTimeoutError("Timed out waiting for the device") from ex

    async def login(self) -> None:
        """Run the SRP handshake and set up the session keys.

        After a previous session the device rejects the first proof it gets
        with a parameter error and accepts the next login, so that case is
        retried once with a fresh key. A device reporting that it is busy is
        retried once after a pause.
        """
        try:
            await self._handshake()
        except _StaleLoginError:
            _LOGGER.debug("Device rejected the first login, retrying once")
        except _RetryableError:
            _LOGGER.debug("Device is busy, retrying the login once")
            await asyncio.sleep(_BUSY_RETRY_DELAY)
        else:
            return
        self._srp = self._srp.fresh()
        await self._handshake()

    async def _handshake(self) -> None:
        challenge = await self._exchange(
            {
                "method": "login",
                "params": {
                    "type": _SETUP_LOGIN_TYPE,
                    "state": 1,
                    "un": USERNAME.decode(),
                    "comp": _COMPRESSION_ZLIB,
                },
            },
            _HANDSHAKE_TIMEOUT,
        )
        result = _check_login(challenge, 2)
        self._compress = result.get("comp") == _COMPRESSION_ZLIB
        try:
            salt = _b64d(result["salt"])
            b_pub = int.from_bytes(_b64d(result["pk"]), "big")
        except _DECODE_ERRORS as ex:
            raise AuthenticationError(f"Malformed login challenge: {challenge}") from ex
        proof = self._srp.process_challenge(salt, b_pub)

        confirm = await self._exchange(
            {
                "method": "login",
                "params": {
                    "type": _SETUP_LOGIN_TYPE,
                    "state": 3,
                    "proof": _b64e(proof),
                    "pk": _b64e(pad(self._srp.public)),
                },
            },
            _HANDSHAKE_TIMEOUT,
        )
        result = _check_login(confirm, 4)
        try:
            device_proof = _b64d(result["proof"])
        except _DECODE_ERRORS as ex:
            raise AuthenticationError(f"Malformed login proof: {confirm}") from ex
        self._srp.verify_server(device_proof)

        self._app_cipher = ChaCha20Poly1305(_derive(self._srp.key, _APP_KEY_INFO))
        self._device_cipher = ChaCha20Poly1305(_derive(self._srp.key, _DEVICE_KEY_INFO))
        self._seq = 0
        _LOGGER.debug("BLE login complete, compression=%s", self._compress)

    async def _read_reply(self, seq: int) -> dict[str, Any]:
        """Return the reply for *seq*, dropping late replies to earlier requests."""
        while True:
            response = _decode_json(await self._link.read_frame())
            _check_error(response, "secure_pass_through")
            outer = _result(response)
            reply_seq = outer.get("seq")
            if not isinstance(reply_seq, int) or reply_seq > seq:
                raise KasaException(f"Unexpected response sequence {reply_seq}")
            if reply_seq == seq:
                return outer
            _LOGGER.debug("Dropping late reply for request %s", reply_seq)

    def _open(self, seq: int, outer: dict[str, Any]) -> dict[str, Any]:
        if self._device_cipher is None:
            raise KasaException("Call login() before sending requests")
        try:
            clear = self._device_cipher.decrypt(
                _nonce(seq), _b64d(outer["data"]) + _b64d(outer["tag"]), None
            )
            if self._compress:
                inflater = zlib.decompressobj()
                clear = inflater.decompress(clear, _MAX_RESPONSE_SIZE)
                if inflater.unconsumed_tail:
                    raise KasaException("Device response is too large")
        except InvalidTag as ex:
            raise KasaException("Device response failed authentication") from ex
        except _DECODE_ERRORS as ex:
            raise KasaException(f"Malformed device response: {ex}") from ex
        return _decode_json(clear)

    async def query(self, method: str, params: Any = None) -> dict[str, Any]:
        """Send an encrypted request and return its ``result``."""
        if self._app_cipher is None:
            raise KasaException("Call login() before sending requests")
        request: dict[str, Any] = {"method": method}
        if params is not None:
            request["params"] = params
        plain = json.dumps(request, separators=(",", ":")).encode()

        async with self._lock:
            self._check_usable()
            seq = self._seq
            self._seq += 1
            envelope: dict[str, Any] = {"seq": seq}
            if self._compress:
                envelope["data_len"] = len(plain)
                plain = zlib.compress(plain)
            sealed = self._app_cipher.encrypt(_nonce(seq), plain, None)
            envelope["data"] = _b64e(sealed[:-_TAG_LEN])
            envelope["tag"] = _b64e(sealed[-_TAG_LEN:])
            body = {"method": "secure_pass_through", "params": envelope}
            try:
                async with asyncio.timeout(_REQUEST_TIMEOUT):
                    await self._link.write_frame(
                        json.dumps(body, separators=(",", ":")).encode()
                    )
                    outer = await self._read_reply(seq)
            except TimeoutError as ex:
                self._timed_out = True
                raise KasaTimeoutError(f"Timed out waiting for {method}") from ex

        inner = self._open(seq, outer)
        _check_error(inner, method)
        result = inner.get("result", {})
        return result if isinstance(result, dict) else {}

    async def get_device_info(self) -> dict[str, Any]:
        """Return ``get_device_info``, with base64 fields decoded."""
        info = await self.query("get_device_info")
        for key in ("ssid", "nickname"):
            info[key] = _decode_text(info.get(key))
        return info

    async def wifi_scan(self) -> list[WifiNetwork]:
        """Return the networks the device can see."""
        networks: list[WifiNetwork] = []
        # Entries received, including malformed ones that are skipped; the
        # device pages by this count.
        received = 0
        # A device that already joined a network returns its empty cached list
        # unless the first page asks for a new scan.
        params: dict[str, Any] = {"start_index": 0, "refresh": 1}
        for _ in range(_MAX_SCAN_PAGES):
            page = await self.query("get_wireless_scan_info", params)
            ap_list = page.get("ap_list")
            if not isinstance(ap_list, list):
                break
            received += len(ap_list)
            networks.extend(
                WifiNetwork(
                    ssid=_decode_text(ap.get("ssid")),
                    key_type=ap.get("key_type"),
                    signal_level=ap.get("signal_level"),
                )
                for ap in ap_list
                if isinstance(ap, dict)
            )
            total = page.get("sum")
            if not ap_list or not isinstance(total, int) or received >= total:
                break
            params = {"start_index": received}
        return networks

    async def reboot(self, delay: int = 1) -> None:
        """Restart the device after *delay* seconds."""
        await self.query("device_reboot", {"delay": delay})

    async def wifi_join(self, ssid: str, password: str, keytype: str) -> None:
        """Send the Wi-Fi credentials; the device connects in the background."""
        params: dict[str, Any] = {
            "ssid": _b64e(ssid.encode()),
            "key_type": keytype,
            "sync": False,
        }
        if password:
            params["password"] = _b64e(password.encode())
        await self.query("set_wifi_info", params)

    async def wait_for_wifi(
        self, timeout: float = 60.0, interval: float = 2.0
    ) -> dict[str, Any]:
        """Wait until the device reports a Wi-Fi connection and return its status.

        Raises :class:`~kasa.exceptions.TimeoutError` with the last status if the
        device does not connect in time, e.g. because the password was wrong.
        """
        status: dict[str, Any] = {}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        polled = False
        while status.get("status") != WifiConnectionStatus.CONNECTED:
            # Check the deadline between polls rather than cancelling one in
            # flight, so a slow reply cannot be left behind on the link. Poll
            # at least once, even with a timeout shorter than the interval.
            if polled and loop.time() + interval > deadline:
                raise WifiJoinTimeoutError(
                    f"The device did not connect to Wi-Fi, last status: {status}"
                )
            await asyncio.sleep(min(interval, max(deadline - loop.time(), 0)))
            status = await self.wifi_status()
            polled = True
        return status

    async def wifi_status(self) -> dict[str, Any]:
        """Return ``get_wifi_conn_status``, with the SSID decoded."""
        status = await self.query("get_wifi_conn_status")
        status["ssid"] = _decode_text(status.get("ssid"))
        return status


def _decode_text(value: Any) -> str:
    """Decode a base64 text field, tolerating absent or malformed values."""
    if not isinstance(value, str) or not value:
        return ""
    try:
        return _b64d(value).decode()
    except _DECODE_ERRORS:
        return value
