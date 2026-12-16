from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import ssl
import struct
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import aiohttp
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESCCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.x509.oid import NameOID, SignatureAlgorithmOID
from ecdsa import NIST256p
from pytest_mock import MockerFixture
from yarl import URL

from kasa.credentials import Credentials
from kasa.deviceconfig import (
    DeviceConfig,
    DeviceConnectionParameters,
    DeviceEncryptionType,
    DeviceFamily,
    TpapParameters,
)
from kasa.exceptions import (
    AuthenticationError,
    DeviceError,
    KasaException,
    SmartErrorCode,
    _ConnectionError,
    _RetryableError,
)
from kasa.httpclient import HttpClient
from kasa.json import dumps as json_dumps
from kasa.json import loads as json_loads
from kasa.protocols import IotProtocol, SmartCamProtocol, SmartProtocol
from kasa.smart import SmartDevice
from kasa.transports import KlapTransportV2, SslAesTransport, tpaptransport
from kasa.transports.sslcontext import get_ssl_context as get_shared_ssl_context
from kasa.transports.tpaptransport import (
    TpapCameraTransport,
    TpapEncryptionSession,
    TpapKasaTransport,
    TpapTransport,
    TpapVacuumTransport,
)

from ..conftest import load_fixture
from ..fakeprotocol_smart import FakeSmartTransport

HOST = "127.0.0.1"
MOCK_USER = "mock@example.com"
MOCK_PWD = "correct_pwd"  # noqa: S105
SECRET_PWD = "secret-pass"  # noqa: S105
MOCK_MAC = "AA:BB:CC:DD:EE:FF"
MOCK_STOK = "MOCKSTOK"
CREDENTIALS = Credentials(MOCK_USER, MOCK_PWD)
DUMMY_QUERY = {"foobar": {"foo": "bar", "bar": "foo"}}
DEVICE_RESPONSE = {"error_code": 0, "result": {"great": "success"}}
PASSWORD_SHADOW = {"type": "password_shadow", "params": {"passwd_id": 2}}
MAC_SHADOW = {"type": "password_shadow", "params": {"passwd_id": 3}}
LOCKED = {
    "error_code": SmartErrorCode.ACCOUNT_ERROR.value,
    "error_info": {"lockedMinute": 30, "failedAttempts": 15, "remainAttempts": 0},
}
RETRYABLE = {"error_code": SmartErrorCode.SESSION_EXPIRED.value}
CAMERAS = (DeviceFamily.SmartIpCamera, DeviceFamily.SmartTapoDoorbell)
OTHER_OWNER = tpaptransport._md5_hex("other@example.com")
#: A reply field the mock device leaves out
ABSENT = object()


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode()


def _hex(text: str) -> bytes:
    return bytes.fromhex("".join(text.split()))


def _transport_class(family: DeviceFamily, https: bool) -> type[TpapTransport]:
    """Return the class the factory picks for the device family."""
    if family in CAMERAS or (family is DeviceFamily.SmartTapoHub and https):
        return TpapCameraTransport
    if family is DeviceFamily.SmartTapoRobovac:
        return TpapVacuumTransport
    if family in (DeviceFamily.IotSmartPlugSwitch, DeviceFamily.IotSmartBulb):
        return TpapKasaTransport
    return TpapTransport


def _transport(
    family: DeviceFamily = DeviceFamily.SmartTapoPlug,
    *,
    https: bool | None = None,
    tpap: TpapParameters | None | object = ABSENT,
    device: MockTpapDevice | None = None,
    credentials: Credentials | None = CREDENTIALS,
    credentials_hash: str | None = None,
    http_port: int | None = None,
    port_override: int | None = None,
) -> TpapTransport:
    # Without tpap, the values the mock device announces
    if tpap is ABSENT:
        mock_device = device or MockTpapDevice(family)
        tpap = TpapParameters._from_tpap_object(mock_device.tpap, mac=mock_device.mac)
    assert tpap is None or isinstance(tpap, TpapParameters)
    config = DeviceConfig(
        HOST,
        credentials=credentials,
        credentials_hash=credentials_hash,
        port_override=port_override,
        connection_type=DeviceConnectionParameters(
            device_family=family,
            encryption_type=DeviceEncryptionType.Tpap,
            https=family in CAMERAS if https is None else https,
            http_port=http_port,
            tpap=tpap,
        ),
    )
    return _transport_class(family, config.connection_type.https)(config=config)


def _discovered(
    tls: int = 0,
    *,
    port: int | None = 80,
    pake: list[int] | None = None,
    dac: bool = False,
    mac: str | None = MOCK_MAC,
    user_hash_type: int | None = None,
    owner: str | None = None,
) -> TpapParameters:
    """Return the values of a UDP discovery reply's tpap object."""
    return TpapParameters(
        tls=tls,
        port=port,
        pake=[2] if pake is None else pake,
        dac=dac,
        mac=mac,
        user_hash_type=user_hash_type,
        owner=owner,
    )


def _patch(mocker: MockerFixture, device: MockTpapDevice) -> MockTpapDevice:
    mocker.patch.object(aiohttp.ClientSession, "post", side_effect=device.post)
    return device


def _compressed(share: str) -> str:
    point = tpaptransport._p256_point(base64.b64decode(share))
    return _b64(point.to_bytes("compressed"))


def build_certificate(
    private_key: ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey,
    subject_common_name: str,
    issuer_common_name: str,
    issuer_private_key: ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey,
    *,
    is_ca: bool = False,
    subject_alt_names: list[x509.GeneralName] | None = None,
    extensions: list[tuple[x509.ExtensionType, bool]] | None = None,
    basic_constraints: bool = True,
    not_valid_after: datetime | None = None,
    path_length: int | None = None,
    rsa_padding: Any = None,
) -> x509.Certificate:
    """Return a certificate for the key, signed by the issuer key."""
    now = datetime.now(UTC).replace(tzinfo=None)
    builder = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject_common_name)])
        )
        .issuer_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_common_name)])
        )
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(not_valid_after or now + timedelta(days=30))
    )
    if basic_constraints:
        builder = builder.add_extension(
            x509.BasicConstraints(ca=is_ca, path_length=path_length),
            critical=True,
        )
    if subject_alt_names:
        builder = builder.add_extension(
            x509.SubjectAlternativeName(subject_alt_names),
            critical=False,
        )
    for extension, critical in extensions or []:
        builder = builder.add_extension(extension, critical=critical)
    return builder.sign(issuer_private_key, hashes.SHA256(), rsa_padding=rsa_padding)


def mac_name(text: bytes, oid: str = "1.0.15961.13.375") -> x509.GeneralName:
    """Return the SubjectAltName otherName a TLS mode 2 certificate names the MAC in."""
    # The otherName value is an OCTET STRING holding the text
    length = len(text)
    header = bytes([0x04, length]) if length < 0x80 else bytes([0x04, 0x81, length])
    return x509.OtherName(x509.ObjectIdentifier(oid), header + text)


def _key(kind: str = "ec") -> ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey:
    if kind == "ec":
        return ec.generate_private_key(ec.SECP256R1())
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _usage(*, cert_sign: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not cert_sign,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=cert_sign,
        crl_sign=cert_sign,
        encipher_only=False,
        decipher_only=False,
    )


UNKNOWN_EXTENSION = x509.UnrecognizedExtension(
    x509.ObjectIdentifier("1.3.6.1.4.1.55555.1"), b"\x05\x00"
)


def _device_cert_der(names: list[x509.GeneralName] | None) -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    device_cert = build_certificate(
        key, "device", "device", key, subject_alt_names=names
    )
    return device_cert.public_bytes(serialization.Encoding.DER)


def _tls_handshake(client_ctx: ssl.SSLContext, server_ctx: ssl.SSLContext) -> None:
    """Run a TLS handshake in memory, raising what the client raises."""
    client_in, client_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    server_in, server_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_ctx.wrap_bio(client_in, client_out)
    server = server_ctx.wrap_bio(server_in, server_out, server_side=True)
    client_done = server_done = False
    for _ in range(10):
        if not client_done:
            try:
                client.do_handshake()
                client_done = True
            except ssl.SSLWantReadError:
                pass
        server_in.write(client_out.read())
        if not server_done:
            try:
                server.do_handshake()
                server_done = True
            except ssl.SSLWantReadError:
                pass
        client_in.write(server_out.read())
        if client_done and server_done:
            return
    raise AssertionError("handshake did not finish")


def _server_context(tmp_path: Any, key: Any) -> ssl.SSLContext:
    """Return a TLS server context with a self-signed certificate for the key."""
    certificate = build_certificate(key, "device", "device", key)
    cert_file, key_file = tmp_path / "device.pem", tmp_path / "device.key"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    # TLS 1.3 suites don't depend on the certificate type, so test TLS 1.2
    server_ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(cert_file, key_file)
    return server_ctx


@pytest.fixture
def dac_chain(monkeypatch: pytest.MonkeyPatch) -> DacChain:
    chain = DacChain()
    monkeypatch.setattr(
        tpaptransport,
        "_TPAP_ROOT_CA_PEM",
        chain.root.public_bytes(serialization.Encoding.PEM).decode(),
    )
    return chain


def test_encrypt(caplog: pytest.LogCaptureFixture) -> None:
    session = TpapEncryptionSession(b"shared-key", 3)

    payload, seq = session.encrypt('{"method": "foobar"}')

    assert seq == 3
    assert payload[:4] == struct.pack(">I", 3)
    assert session.decrypt(payload, seq) == b'{"method": "foobar"}'
    # A reply decrypts with the sequence number it carries
    reply, _ = TpapEncryptionSession(b"shared-key", 7).encrypt(b"reply")
    with caplog.at_level(logging.DEBUG):
        assert session.decrypt(reply, 6) == b"reply"
    assert "unexpected rseq 7 (expected 6)" in caplog.text
    assert session.encrypt(b"{}")[1] == 4


def test_session_keys() -> None:
    def hkdf(salt: bytes, info: bytes, length: int) -> bytes:
        return HKDF(hashes.SHA256(), length, salt, info).derive(b"shared-key")

    key, base_nonce = TpapEncryptionSession.key_nonce_from_shared(b"shared-key")

    assert key == hkdf(b"tp-kdf-salt-aes128-key", b"tp-kdf-info-aes128-key", 16)
    assert base_nonce == hkdf(b"tp-kdf-salt-aes128-iv", b"tp-kdf-info-aes128-iv", 12)

    session = TpapEncryptionSession(b"shared-key", 5)
    payload, _ = session.encrypt(b"data")
    nonce = base_nonce[:-4] + struct.pack(">I", 5)
    assert payload[4:] == AESCCM(key, tag_length=16).encrypt(nonce, b"data", None)


@pytest.mark.parametrize(
    ("family", "https", "http_port", "port_override", "tpap", "url"),
    [
        # The values the mock device announces: tls 0, port 80, pake [2]
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            None,
            None,
            None,
            ABSENT,
            "http://127.0.0.1:80/",
            id="plug",
        ),
        pytest.param(
            DeviceFamily.SmartKasaPlug,
            None,
            None,
            None,
            ABSENT,
            "http://127.0.0.1:80/",
            id="kasa-plug",
        ),
        pytest.param(
            DeviceFamily.SmartTapoHub,
            None,
            None,
            None,
            ABSENT,
            "http://127.0.0.1:80/",
            id="hub",
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac,
            None,
            None,
            None,
            ABSENT,
            "http://127.0.0.1:80/",
            id="robovac",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            None,
            None,
            None,
            ABSENT,
            "http://127.0.0.1:80/",
            id="kasa-iot-bulb",
        ),
        pytest.param(
            DeviceFamily.IotSmartPlugSwitch,
            None,
            None,
            None,
            ABSENT,
            "http://127.0.0.1:80/",
            id="kasa-iot-plug",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            None,
            None,
            None,
            ABSENT,
            "https://127.0.0.1:80/",
            id="camera",
        ),
        pytest.param(
            DeviceFamily.SmartTapoDoorbell,
            None,
            None,
            None,
            ABSENT,
            "https://127.0.0.1:80/",
            id="doorbell",
        ),
        # The values of a UDP discovery reply
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            False,
            80,
            None,
            _discovered(0, port=80),
            "http://127.0.0.1:80/",
            id="p115-plug",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            False,
            80,
            None,
            _discovered(1, port=None),
            "https://127.0.0.1:4433/",
            id="plug-tls-without-port",
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac,
            True,
            4433,
            None,
            _discovered(2, port=4433),
            "https://127.0.0.1:4433/",
            id="rv50-robovac",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            None,
            None,
            _discovered(1, port=443),
            "https://127.0.0.1:443/",
            id="c510w-camera",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            None,
            None,
            _discovered(1, port=None),
            "https://127.0.0.1:443/",
            id="camera-without-port",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            None,
            None,
            _discovered(0, port=None),
            "https://127.0.0.1:443/",
            id="camera-is-always-https",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            False,
            8080,
            None,
            _discovered(0, port=None),
            "http://127.0.0.1:8080/",
            id="plug-without-port-takes-http-port",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            False,
            80,
            8080,
            _discovered(0, port=None),
            "http://127.0.0.1:8080/",
            id="plug-without-port-keeps-port-override",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            False,
            80,
            8080,
            _discovered(0, port=80),
            "http://127.0.0.1:8080/",
            id="port-override-wins-over-tpap-port",
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac,
            True,
            4433,
            9443,
            _discovered(2, port=None),
            "https://127.0.0.1:9443/",
            id="port-override-wins-over-https-default",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            None,
            8443,
            _discovered(1, port=443),
            "https://127.0.0.1:8443/",
            id="camera-port-override",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            False,
            80,
            8080,
            _discovered(0, port=80),
            "http://127.0.0.1:8080/",
            id="kasa-iot-port-override-wins",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            True,
            8443,
            None,
            _discovered(0, port=None),
            "http://127.0.0.1:80/",
            id="plug-without-port-over-https-takes-80",
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac,
            True,
            None,
            None,
            _discovered(0, port=None),
            "http://127.0.0.1:443/",
            id="robovac-without-any-port-takes-443",
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac,
            True,
            4433,
            None,
            _discovered(0, port=None),
            "http://127.0.0.1:4433/",
            id="robovac-without-port-takes-http-port",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            False,
            None,
            None,
            _discovered(1, port=None),
            "https://127.0.0.1:443/",
            id="camera-without-any-port-takes-443",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            8443,
            None,
            _discovered(1, port=None),
            "https://127.0.0.1:8443/",
            id="camera-without-port-takes-http-port",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            False,
            80,
            None,
            _discovered(0, port=80),
            "http://127.0.0.1:80/",
            id="kl420l5-kasa-iot",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            False,
            9999,
            None,
            _discovered(1, port=None),
            "https://127.0.0.1:80/",
            id="kasa-iot-tls-without-port",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            False,
            9999,
            None,
            _discovered(2, port=4433),
            "https://127.0.0.1:4433/",
            id="kasa-iot-tls-port",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            False,
            9999,
            None,
            _discovered(3, port=None),
            "https://127.0.0.1:80/",
            id="kasa-iot-any-tls-but-0-is-https",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            False,
            9999,
            8080,
            _discovered(0, port=None),
            "http://127.0.0.1:8080/",
            id="kasa-iot-keeps-port-override",
        ),
        # Manual values, and the defaults of the UDP parser for bad values
        pytest.param(
            DeviceFamily.IotSmartBulb,
            False,
            9999,
            None,
            TpapParameters(tls=1, port=0, pake=[0, 2], dac=True, mac=MOCK_MAC),
            "https://127.0.0.1:80/",
            id="manual-values",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            None,
            None,
            None,
            TpapParameters._from_tpap_object(
                {
                    "tls": "bad",
                    "port": "bad",
                    "pake": [0],
                    "user_hash_type": "x",
                    "dac": 2,
                },
                mac=MOCK_MAC,
            ),
            "http://127.0.0.1:80/",
            id="normalized-values",
        ),
    ],
)
async def test_handshake(
    mocker: MockerFixture,
    family: DeviceFamily,
    https: bool | None,
    http_port: int | None,
    port_override: int | None,
    tpap: Any,
    url: str,
) -> None:
    device = _patch(mocker, MockTpapDevice(family))
    transport = _transport(
        family,
        https=https,
        http_port=http_port,
        port_override=port_override,
        tpap=tpap,
        device=device,
    )
    tls, pake = (0, [2]) if tpap is ABSENT else (tpap.tls, tpap.pake)

    await transport.perform_handshake()
    # A new login after a reset does not ask the device either
    await transport.reset()
    await transport.perform_handshake()

    assert transport._encryption_session is not None
    assert device.calls == Counter(pake_register=2, pake_share=2)
    assert {str(u) for u in device.urls} == {str(URL(url))}
    if tls == 2:
        assert all(context.verify_mode == ssl.CERT_REQUIRED for context in device.ssl)
    for register in device.params["pake_register"]:
        assert register["username"] == tpaptransport._md5_hex("admin")
        assert register["passcode_type"] == (
            "default_userpw" if pake == [0] else "userpw"
        )
        assert register["cipher_suites"] == [1]
        assert "stok" not in register
    assert all("dac_nonce" not in share for share in device.params["pake_share"])
    assert await transport.send(json_dumps(DUMMY_QUERY)) == DEVICE_RESPONSE
    assert device.last_request == DUMMY_QUERY


@pytest.mark.parametrize(
    ("family", "https", "tls", "port", "ports"),
    [
        pytest.param(
            DeviceFamily.SmartTapoPlug, False, 0, 81, [80] + [81] * 4, id="plug"
        ),
        pytest.param(
            DeviceFamily.SmartKasaPlug, False, 0, 81, [80] + [81] * 4, id="kasa-plug"
        ),
        pytest.param(
            DeviceFamily.SmartTapoHub, False, 0, 81, [80] + [81] * 4, id="hub"
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac,
            True,
            2,
            10443,
            [4433] + [10443] * 4,
            id="robovac",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb, False, 0, 81, [80] + [81] * 4, id="kasa-iot-bulb"
        ),
        pytest.param(
            DeviceFamily.IotSmartPlugSwitch,
            False,
            0,
            81,
            [80] + [81] * 4,
            id="kasa-iot-plug",
        ),
        # The RV50's https reply announces tls 0, and it logs in with verified TLS
        pytest.param(
            DeviceFamily.SmartTapoRobovac, True, 0, 4433, [4433] * 5, id="rv50-tls-0"
        ),
    ],
)
async def test_handshake_lookup(
    mocker: MockerFixture,
    family: DeviceFamily,
    https: bool,
    tls: int,
    port: int,
    ports: list[int],
) -> None:
    device = _patch(mocker, MockTpapDevice(family, tls=tls, port=port))
    transport = _transport(family, https=https, tpap=None)
    post = mocker.spy(transport._http_client, "post")
    stored = transport._config.to_dict()

    try:
        await transport.perform_handshake()
        await transport.reset()
        await transport.perform_handshake()

        assert transport._encryption_session is not None
        assert device.calls == Counter(discover=1, pake_register=2, pake_share=2)
        lookup = post.await_args_list[0]
        assert lookup.kwargs["json"] == {
            "method": "login",
            "params": {"sub_method": "discover"},
        }
        assert "Authorization" not in lookup.kwargs["headers"]
        assert all(url.scheme == ("https" if https else "http") for url in device.urls)
        assert [url.port for url in device.urls] == ports
        if https:
            assert device.ssl[0] is await get_shared_ssl_context()
            assert all(
                context.verify_mode == ssl.CERT_REQUIRED for context in device.ssl[1:]
            )
        else:
            assert device.ssl == [False] * 5
        assert transport._config.to_dict() == stored
        assert transport._config.connection_type.tpap is None
    finally:
        await transport.close()


async def test_handshake_lookup_follows_the_host(mocker: MockerFixture) -> None:
    endpoint = _patch(mocker, MockTpapDevice())
    transport = _transport(tpap=None)
    protocol = SmartProtocol(transport=transport)
    device = SmartDevice(host=HOST, protocol=protocol)

    try:
        device.host = "device.example.invalid"
        await transport.perform_handshake()
        await transport.reset()
        device.host = "new.example.invalid"
        await transport.perform_handshake()

        assert endpoint.urls == [
            URL(f"http://{HOST}/"),
            URL("http://device.example.invalid/"),
            URL("http://device.example.invalid/"),
            URL("http://new.example.invalid/"),
            URL("http://new.example.invalid/"),
        ]
    finally:
        await protocol.close()


async def test_handshake_lookup_after_a_timeout(mocker: MockerFixture) -> None:
    device = MockTpapDevice()

    async def post(url: URL, **kwargs: Any) -> MockTpapDevice._mock_response:
        if post_mock.call_count == 1:
            raise TimeoutError
        return await device.post(url, **kwargs)

    post_mock = mocker.patch.object(aiohttp.ClientSession, "post", side_effect=post)
    mocker.patch.object(SmartProtocol, "BACKOFF_SECONDS_AFTER_TIMEOUT", 0)
    transport = _transport(tpap=None)
    protocol = SmartProtocol(transport=transport)

    try:
        assert await protocol.query(DUMMY_QUERY, retry_count=2)

        assert post_mock.call_args_list[0] == post_mock.call_args_list[1]
        assert device.calls == Counter(
            discover=1, pake_register=1, pake_share=1, request=1
        )
    finally:
        await protocol.close()


async def test_handshake_from_a_stored_config(mocker: MockerFixture) -> None:
    device = _patch(mocker, MockTpapDevice())
    transport = _transport(tpap=_discovered(0, port=80))
    stored = transport._config.to_dict_control_credentials(
        credentials_hash=transport.credentials_hash
    )
    transport = TpapTransport(config=DeviceConfig.from_dict(stored))

    await transport.perform_handshake()

    assert device.calls["discover"] == 0
    assert transport._encryption_session is not None


MAC_SETTINGS = [
    (DeviceFamily.SmartTapoPlug, 2, [2], "tls-2"),
    (DeviceFamily.IotSmartBulb, 3, [2], "kasa-tls-3"),
    (DeviceFamily.SmartTapoPlug, 0, [0], "default-passcode"),
    (DeviceFamily.SmartIpCamera, 1, [1], "camera-setup-code"),
]
BAD_MACS = [
    (None, "none"),
    ("", "empty"),
    ("not-a-mac", "text"),
    ("AA:BB:CC", "short"),
    ("00" * 7, "long"),
    ("AA:BB:CC:DD:EE:\ufb00", "non-ascii"),
]


@pytest.mark.parametrize(
    ("family", "https", "tpap", "match"),
    [
        pytest.param(DeviceFamily.SmartTapoHub, True, None, "missing", id="camera-hub"),
        pytest.param(DeviceFamily.SmartIpCamera, True, None, "missing", id="camera"),
        pytest.param(
            DeviceFamily.SmartTapoDoorbell, True, None, "missing", id="doorbell"
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            False,
            TpapParameters(pake=None, mac=MOCK_MAC),
            "pake",
            id="pake-missing",
        ),
        *[
            pytest.param(
                family,
                family in CAMERAS,
                _discovered(tls, pake=pake, mac=mac),
                "MAC",
                id=f"{setting}-mac-{mac_name_}",
            )
            for family, tls, pake, setting in MAC_SETTINGS
            for mac, mac_name_ in BAD_MACS
        ],
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            False,
            TpapParameters(tls=-1, pake=[2], mac=MOCK_MAC),
            "non-negative TLS mode",
            id="negative-tls",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            False,
            TpapParameters(port=70000, pake=[2], mac=MOCK_MAC),
            "invalid TPAP port",
            id="invalid-port",
        ),
    ],
)
async def test_handshake_errors(
    mocker: MockerFixture,
    family: DeviceFamily,
    https: bool,
    tpap: TpapParameters | None,
    match: str,
) -> None:
    device = _patch(mocker, MockTpapDevice(family))
    transport = _transport(family, https=https, tpap=tpap)
    post = mocker.spy(transport._http_client, "post")

    with pytest.raises(
        KasaException, match=f"TPAP connection parameters for {HOST} .*{match}"
    ) as exc_info:
        await transport.perform_handshake()

    assert type(exc_info.value) is KasaException
    post.assert_not_awaited()
    assert not device.calls
    assert transport._http_client._client_session is None
    assert transport._encryption_session is None


@pytest.mark.parametrize(
    ("family", "protocol_class", "https", "lookup", "match"),
    [
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            SmartProtocol,
            False,
            {"error_code": 0, "result": {}},
            "were not supplied by the device",
            id="no-values",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            IotProtocol,
            False,
            {"error_code": 0, "result": {}},
            "were not supplied by the device",
            id="kasa-iot-no-values",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            SmartCamProtocol,
            True,
            None,
            "are missing",
            id="camera-no-lookup",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            SmartProtocol,
            False,
            {"error_code": 0, "result": {"tpap": {"tls": 0}}},
            "pake",
            id="no-pake",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            SmartProtocol,
            False,
            {"error_code": 0, "result": {"tpap": {"pake": ["bad"]}}},
            "pake",
            id="invalid-pake",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            SmartProtocol,
            True,
            {"error_code": 0, "result": {"tpap": {"tls": 0, "pake": [2]}}},
            "MAC",
            id="no-mac-for-verified-tls",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            SmartProtocol,
            False,
            (500, b""),
            r"could not be read from the device \(HTTP 500\)",
            id="lookup-status",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            SmartProtocol,
            False,
            (200, b"[1]"),
            r"could not be read from the device \(HTTP 200\)",
            id="lookup-not-an-object",
        ),
    ],
)
async def test_handshake_errors_through_the_protocol(
    mocker: MockerFixture,
    family: DeviceFamily,
    protocol_class: type[SmartProtocol] | type[IotProtocol],
    https: bool,
    lookup: Any,
    match: str,
) -> None:
    device = _patch(mocker, MockTpapDevice(family, replies={"discover": lookup}))
    transport = _transport(family, https=https, tpap=None)
    stored = transport._config.to_dict()
    assert DeviceConfig.from_dict(stored).connection_type.tpap is None
    protocol = protocol_class(transport=transport)
    reset = mocker.spy(transport, "reset")
    close = mocker.spy(transport._http_client, "close")

    try:
        with pytest.raises(
            KasaException, match=f"TPAP connection parameters.*{match}"
        ) as exc_info:
            await protocol.query(DUMMY_QUERY, retry_count=5)

        assert not isinstance(exc_info.value, (AuthenticationError, _RetryableError))
        reset.assert_awaited_once()
        assert device.calls == Counter(discover=int(lookup is not None))
        assert transport._config.to_dict() == stored
        assert transport._config.connection_type.tpap is None
        assert transport._encryption_session is None
    finally:
        await protocol.close()

    close.assert_awaited_once()
    assert transport._http_client._client_session is None
    assert transport._config.to_dict() == stored


async def test_ssl_context_needs_the_settings() -> None:
    transport = _transport(DeviceFamily.SmartTapoRobovac, https=True, tpap=None)

    with pytest.raises(KasaException, match="TPAP connection parameters"):
        await transport._get_ssl_context()
    assert transport._http_client._client_session is None


@pytest.mark.parametrize(
    ("family", "pake", "expected"),
    [
        pytest.param(
            DeviceFamily.SmartIpCamera, [1], "setupcode", id="camera-setup-code"
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera, [0, 1], "setupcode", id="camera-one-before-zero"
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera, [1, 2], "userpw", id="camera-two-before-one"
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera, [0, 2], "userpw", id="camera-two-before-zero"
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera, [3], "shared_token", id="camera-token"
        ),
        pytest.param(DeviceFamily.SmartIpCamera, [], None, id="camera-empty-pake"),
        pytest.param(DeviceFamily.SmartIpCamera, None, None, id="camera-no-pake"),
        pytest.param(DeviceFamily.SmartTapoPlug, [0], "default_userpw", id="pake-0"),
        pytest.param(DeviceFamily.SmartTapoPlug, [1], "default_userpw", id="pake-1"),
        pytest.param(DeviceFamily.SmartTapoPlug, [5], "userpw", id="pake-5"),
        pytest.param(DeviceFamily.SmartTapoPlug, [2, 3], "userpw", id="two-before-3"),
        pytest.param(
            DeviceFamily.SmartTapoPlug, [0, 2], "default_userpw", id="zero-before-2"
        ),
        pytest.param(DeviceFamily.SmartTapoPlug, [], "default_userpw", id="empty-pake"),
        pytest.param(DeviceFamily.SmartTapoPlug, None, None, id="no-pake"),
        pytest.param(DeviceFamily.SmartTapoBulb, [5], "userpw", id="bulb-pake-5"),
        pytest.param(DeviceFamily.SmartTapoHub, [2], "userpw", id="hub"),
        pytest.param(DeviceFamily.IotSmartBulb, [2], "userpw", id="kasa-iot-pake-2"),
        pytest.param(
            DeviceFamily.IotSmartPlugSwitch, [0, 2], "userpw", id="kasa-iot-two-first"
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb, [2, 3], "userpw", id="kasa-iot-two-before-3"
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb, [3], "shared_token", id="kasa-iot-token"
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb, [0], "default_userpw", id="kasa-iot-pake-0"
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb, [1], "default_userpw", id="kasa-iot-pake-1"
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb, [5], "default_userpw", id="kasa-iot-pake-5"
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb, [], "default_userpw", id="kasa-iot-empty"
        ),
        pytest.param(DeviceFamily.IotSmartBulb, None, None, id="kasa-iot-no-pake"),
        pytest.param(
            DeviceFamily.SmartTapoRobovac, [2, 3], "userpw", id="vacuum-two-before-3"
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac, [5], "default_userpw", id="vacuum-pake-5"
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac, [9], "default_userpw", id="vacuum-unknown"
        ),
        pytest.param(DeviceFamily.SmartTapoRobovac, None, None, id="vacuum-no-pake"),
    ],
)
async def test_login_passcode_type(
    mocker: MockerFixture,
    family: DeviceFamily,
    pake: list[int] | None,
    expected: str | None,
) -> None:
    # The device refuses the registration: only the request matters here
    refused = {"error_code": SmartErrorCode.UNKNOWN_METHOD_ERROR.value}
    device = _patch(mocker, MockTpapDevice(family, replies={"pake_register": refused}))
    transport = _transport(
        family,
        tpap=TpapParameters(tls=int(family in CAMERAS), pake=pake, mac=MOCK_MAC),
    )

    if expected is None:
        with pytest.raises(KasaException, match="TPAP connection parameters.*pake"):
            await transport.perform_handshake()
        assert not device.calls
        return

    with pytest.raises(DeviceError, match="UNKNOWN_METHOD_ERROR"):
        await transport.perform_handshake()
    assert {p["passcode_type"] for p in device.params["pake_register"]} == {expected}


DEFAULT_PASSCODE = TpapTransport.generate_default_passcode(MOCK_MAC)


@pytest.mark.parametrize(
    ("family", "tpap", "device_kwargs", "credentials", "register"),
    [
        # The account is only tried on a device it owns, as in the Tapo app
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(owner=tpaptransport._md5_hex(MOCK_USER)),
            {},
            CREDENTIALS,
            {},
            id="owner",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(owner=tpaptransport._md5_hex(MOCK_USER).upper()),
            {},
            CREDENTIALS,
            {},
            id="owner-hex-case",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(owner=tpaptransport._md5_hex(MOCK_USER)),
            {},
            Credentials(f" {MOCK_USER.upper()}", MOCK_PWD),
            {},
            id="owner-email",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(owner=tpaptransport._md5_hex("5550100@tplink.id")),
            {},
            Credentials("5550100", MOCK_PWD),
            {},
            id="owner-phone",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(owner=None),
            {},
            CREDENTIALS,
            {},
            id="no-owner",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(pake=[0], owner=OTHER_OWNER),
            {},
            CREDENTIALS,
            {"passcode_type": "default_userpw"},
            id="default-passcode-of-another-owner",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(user_hash_type=1),
            {},
            CREDENTIALS,
            {"username": tpaptransport._md5_hex("admin")},
            id="user-hash-type-only-on-cameras",
        ),
        # The passcode is encoded as the device's extra_crypt says
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(),
            {"extra_crypt": None, "passcodes": {"userpw": f"{MOCK_USER}/{MOCK_PWD}"}},
            CREDENTIALS,
            {},
            id="user-and-password",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(),
            {
                "extra_crypt": MAC_SHADOW,
                "passcodes": {
                    "userpw": tpaptransport._sha1_hex(
                        tpaptransport._md5_hex(MOCK_USER) + "_" + MOCK_MAC
                    )
                },
            },
            CREDENTIALS,
            {},
            id="user-and-mac-shadow",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(pake=[0]),
            {
                "extra_crypt": PASSWORD_SHADOW,
                "passcodes": {
                    "default_userpw": tpaptransport._sha1_hex(DEFAULT_PASSCODE)
                },
            },
            CREDENTIALS,
            {"passcode_type": "default_userpw"},
            id="default-passcode-encoded",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(pake=[0]),
            {
                "extra_crypt": MAC_SHADOW,
                "passcodes": {"default_userpw": DEFAULT_PASSCODE},
            },
            CREDENTIALS,
            {"passcode_type": "default_userpw"},
            id="default-passcode-has-no-user",
        ),
        # A device bound to no account announces pake 0, the default passcode
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            _discovered(pake=[0], owner=""),
            {},
            None,
            {"passcode_type": "default_userpw"},
            id="unbound-without-credentials",
        ),
        # A device that sends its share compressed logs in, as on 604f4bb
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            ABSENT,
            {"register": {"dev_share": _compressed}},
            CREDENTIALS,
            {},
            id="compressed-share",
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac,
            ABSENT,
            {"register": {"dev_share": _compressed}},
            CREDENTIALS,
            {},
            id="vacuum-compressed-share",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            ABSENT,
            {"register": {"dev_share": _compressed}},
            CREDENTIALS,
            {},
            id="kasa-iot-compressed-share",
        ),
        # Without an iteration count, both sides use 10000
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            ABSENT,
            {"register": {"iterations": None}},
            CREDENTIALS,
            {},
            id="null-iterations",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            ABSENT,
            {"register": {"iterations": ABSENT}},
            CREDENTIALS,
            {},
            id="no-iterations",
        ),
    ],
)
async def test_login(
    mocker: MockerFixture,
    family: DeviceFamily,
    tpap: Any,
    device_kwargs: dict[str, Any],
    credentials: Credentials | None,
    register: dict[str, Any],
) -> None:
    device = _patch(mocker, MockTpapDevice(family, **device_kwargs))
    transport = _transport(family, tpap=tpap, credentials=credentials, device=device)

    assert await transport.send(json_dumps(DUMMY_QUERY)) == DEVICE_RESPONSE

    assert device.calls == Counter(pake_register=1, pake_share=1, request=1)
    params = device.params["pake_register"][0]
    assert params.items() >= register.items()
    # The offer the Tapo and Kasa apps make
    assert params["cipher_suites"] == [1]
    assert params["encryption"] == ["aes_128_ccm"]


@pytest.mark.parametrize(
    ("family", "https", "tpap", "device_kwargs", "register", "shares"),
    [
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            _discovered(1, user_hash_type=1),
            {},
            {"username": tpaptransport._sha256_hex_upper("admin")},
            None,
            id="user-hash-type-sha256",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            _discovered(1, user_hash_type=0),
            {},
            {"username": tpaptransport._md5_hex("admin")},
            None,
            id="user-hash-type-md5",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            _discovered(1),
            {},
            {"username": tpaptransport._md5_hex("admin")},
            None,
            id="user-hash-type-not-set",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            _discovered(1),
            {
                "extra_crypt": PASSWORD_SHADOW,
                "passcodes": {
                    "userpw": tpaptransport._sha1_hex(tpaptransport._md5_hex(MOCK_PWD))
                },
            },
            {},
            None,
            id="encodes-the-hash",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            _discovered(1, pake=[0]),
            {
                "extra_crypt": PASSWORD_SHADOW,
                "passcodes": {
                    "default_userpw": tpaptransport._sha1_hex(DEFAULT_PASSCODE)
                },
            },
            {},
            None,
            id="default-passcode-encoded",
        ),
        # Each password hash, md5 first
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            ABSENT,
            {"passcodes": {"userpw": tpaptransport._md5_hex(MOCK_PWD)}},
            {},
            1,
            id="md5",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            ABSENT,
            {"passcodes": {"userpw": tpaptransport._sha256_hex_upper(MOCK_PWD)}},
            {},
            2,
            id="sha256",
        ),
        # H200 and H500 hubs, SMART.TAPOHUB over https, follow the camera rules
        pytest.param(
            DeviceFamily.SmartTapoHub,
            True,
            _discovered(1, port=443),
            {
                "camera": True,
                "passcodes": {"userpw": tpaptransport._sha256_hex_upper(MOCK_PWD)},
            },
            {"username": tpaptransport._md5_hex("admin")},
            2,
            id="hub-manual-values",
        ),
        pytest.param(
            DeviceFamily.SmartTapoHub,
            True,
            _discovered(0, port=None, dac=True, user_hash_type=1),
            {
                "camera": True,
                "passcodes": {"userpw": tpaptransport._sha256_hex_upper(MOCK_PWD)},
            },
            {"username": tpaptransport._sha256_hex_upper("admin")},
            2,
            id="hub-discovery-values",
        ),
        # On the LAN a camera's setup code is not known, as in the Tapo app
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            _discovered(1, pake=[1]),
            {"pake": [1], "passcodes": {"setupcode": DEFAULT_PASSCODE}},
            {"passcode_type": "setupcode"},
            1,
            id="setup-code",
        ),
        # A camera's password needs no account user name or MAC
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            _discovered(1, mac=None),
            {"extra_crypt": MAC_SHADOW},
            {},
            1,
            id="mac-shadow-without-mac",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            True,
            ABSENT,
            {"register": {"dev_share": _compressed}},
            {},
            1,
            id="compressed-share",
        ),
    ],
)
async def test_login_camera(
    mocker: MockerFixture,
    family: DeviceFamily,
    https: bool,
    tpap: Any,
    device_kwargs: dict[str, Any],
    register: dict[str, Any],
    shares: int | None,
) -> None:
    device = _patch(mocker, MockTpapDevice(family, **device_kwargs))
    transport = _transport(family, https=https, tpap=tpap, device=device)
    port = (80 if tpap is ABSENT else tpap.port) or 443

    assert await transport.send(json_dumps(DUMMY_QUERY)) == DEVICE_RESPONSE

    if shares is not None:
        assert device.calls == Counter(
            pake_register=shares, pake_share=shares, request=1
        )
        assert device.failed_attempts == shares - 1
    # No in-band discover, https on the camera port, and no attestation
    assert {str(url) for url in device.urls if url.path == "/"} == {
        str(URL(f"https://{HOST}:{port}/"))
    }
    for params in device.params["pake_register"]:
        assert params.items() >= register.items()
        assert "auth_type" not in params
    assert all("dac_nonce" not in share for share in device.params["pake_share"])


@pytest.mark.parametrize(
    ("family", "device_kwargs", "transport_kwargs", "error", "match", "calls"),
    [
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {"replies": {"pake_register": (500, b"")}},
            {},
            KasaException,
            "unexpected status code 500 to pake_register",
            (1, 0),
            id="register-status",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {"replies": {"pake_register": (200, b'["private-device-reply"]')}},
            {},
            KasaException,
            r"^Device 127\.0\.0\.1 responded with unexpected TPAP response "
            r"\(not a JSON object\) to pake_register$",
            (1, 0),
            id="register-not-an-object",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {"replies": {"pake_register": {"error_code": 0}}},
            {},
            KasaException,
            "no result object",
            (1, 0),
            id="register-no-result",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {"register": {"extra_crypt": "password_shadow"}},
            {},
            KasaException,
            r"unexpected TPAP response \(invalid extra_crypt\) to pake_register",
            (1, 0),
            id="register-extra-crypt-not-an-object",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {"replies": {"pake_register": {"error_code": -99999}}},
            {},
            DeviceError,
            "INTERNAL_UNKNOWN_ERROR",
            (1, 0),
            id="register-unknown-error-code",
        ),
        *[
            pytest.param(
                DeviceFamily.SmartTapoPlug,
                {"register": register},
                {},
                KasaException,
                match,
                (1, 0),
                id=f"register-{name}",
            )
            for register, match, name in [
                ({"dev_random": ""}, "missing dev_random", "no-dev-random"),
                ({"dev_salt": ABSENT}, "missing dev_salt", "no-dev-salt"),
                ({"dev_share": ""}, "missing dev_share", "no-dev-share"),
                ({"iterations": 0}, "invalid iterations", "no-iterations"),
                ({"iterations": "bad"}, "invalid iterations", "bad-iterations"),
                ({"iterations": 1_000_000}, "invalid iterations", "many-iterations"),
                ({"iterations": 100.5}, "invalid iterations", "fraction-iterations"),
                ({"encryption": "bogus"}, "unsupported session cipher", "bad-cipher"),
                ({"encryption": ""}, "missing encryption", "no-cipher"),
                ({"cipher_suites": "bad"}, "invalid cipher_suites", "suite-text"),
            ]
        ],
        # A suite or cipher the client didn't offer, though the apps take any
        # they support; and only the integer 1 is suite 1
        *[
            pytest.param(
                DeviceFamily.SmartTapoPlug,
                {"suite": suite},
                {},
                KasaException,
                f"unsupported cipher suite {suite}",
                (1, 0),
                id=f"suite-{suite}",
            )
            for suite in [0, 2, 3, 4, 5, 6, 7, 8, 9]
        ],
        *[
            pytest.param(
                DeviceFamily.SmartTapoPlug,
                {"cipher": cipher},
                {},
                KasaException,
                f"unsupported session cipher {cipher}",
                (1, 0),
                id=f"cipher-{cipher}",
            )
            for cipher in [
                "aes_256_ccm",
                "chacha20_poly1305",
                "AES_128_CCM",
                "aes-128-ccm",
            ]
        ],
        *[
            pytest.param(
                DeviceFamily.SmartTapoPlug,
                {"register": {"cipher_suites": suite}},
                {},
                KasaException,
                "invalid cipher_suites",
                (1, 0),
                id=f"suite-{name}",
            )
            for suite, name in [
                (True, "json-true"),
                (1.0, "float"),
                (1.5, "fraction"),
                ("1", "string"),
                ([1], "list"),
                (None, "null"),
                (ABSENT, "absent"),
            ]
        ],
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {"share_at_infinity": True},
            {},
            KasaException,
            "invalid values",
            (1, 0),
            id="share-at-infinity",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {
                "extra_crypt": {
                    "type": "password_shadow",
                    "params": {"passwd_id": 5, "passwd_prefix": "$5$rounds=999999$s"},
                }
            },
            {},
            KasaException,
            "too many passwd_prefix rounds",
            (1, 0),
            id="too-many-crypt-rounds",
        ),
        # passlib refuses these, so the login stops before pake_share. Cameras
        # hash the password first, so a NUL never reaches crypt() there.
        *[
            pytest.param(
                family,
                {
                    "password": password,
                    "extra_crypt": {
                        "type": "password_shadow",
                        "params": {
                            "passwd_id": 1 if prefix.startswith("$1$") else 5,
                            "passwd_prefix": prefix,
                        },
                    },
                },
                {"credentials": Credentials(MOCK_USER, password)},
                KasaException,
                f"Error trying to encode the password for device {HOST}: ",
                (1, 0),
                id=name,
            )
            for family, prefix, password, name in [
                (DeviceFamily.SmartTapoPlug, "$1$te!t", MOCK_PWD, "tapo-salt"),
                (DeviceFamily.SmartTapoRobovac, "$1$te!t", MOCK_PWD, "vacuum-salt"),
                (DeviceFamily.IotSmartBulb, "$1$te!t", MOCK_PWD, "kasa-salt"),
                (DeviceFamily.SmartIpCamera, "$1$te!t", MOCK_PWD, "camera-salt"),
                (DeviceFamily.SmartTapoPlug, "$5$test", "pw\x00x", "tapo-nul"),
                (DeviceFamily.SmartTapoRobovac, "$5$test", "pw\x00x", "vacuum-nul"),
                (DeviceFamily.IotSmartBulb, "$1$test", "pw\x00x", "kasa-nul"),
            ]
        ],
        # Each try is a login the device counts, so an empty passcode is never sent
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {},
            {"credentials": Credentials(MOCK_USER, ""), "tpap": _discovered()},
            AuthenticationError,
            "Credentials must be supplied",
            (0, 0),
            id="no-password",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            {},
            {"credentials": Credentials(MOCK_USER, ""), "tpap": _discovered(1)},
            AuthenticationError,
            "Credentials must be supplied",
            (0, 0),
            id="camera-no-password",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {},
            {"tpap": _discovered(owner=OTHER_OWNER)},
            AuthenticationError,
            "owned by another",
            (0, 0),
            id="other-owner",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {},
            {"tpap": _discovered(pake=[3], owner=OTHER_OWNER)},
            AuthenticationError,
            "owned by another",
            (0, 0),
            id="other-owner-token",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {"password": "other"},
            {},
            AuthenticationError,
            r"Error in pake_share: 127\.0\.0\.1: STAT_ACCESS_ERROR\(-2203\) ",
            (1, 1),
            id="share-wrong-password",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {"replies": {"pake_share": {"error_code": -1501}}},
            {},
            AuthenticationError,
            r"Error in pake_share: 127\.0\.0\.1: LOGIN_ERROR\(-1501\)",
            (1, 1),
            id="share-authentication",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {"replies": {"pake_share": {"error_code": -40401}}},
            {},
            DeviceError,
            r"SESSION_EXPIRED\(-40401\)",
            (1, 1),
            id="share-other-code",
        ),
        # Only a readable error code is the device's answer to a camera's hash
        *[
            pytest.param(
                DeviceFamily.SmartIpCamera,
                {"replies": {"pake_share": (500, {"error_code": code})}},
                {},
                KasaException,
                "unexpected status code 500 to pake_share",
                (1, 1),
                id=f"camera-share-status-{name}",
            )
            for code, name in [(None, "null"), ([1], "array"), ("bad", "text")]
        ],
        pytest.param(
            DeviceFamily.SmartIpCamera,
            {"replies": {"pake_share": (500, {"error_code": -99999})}},
            {},
            DeviceError,
            "INTERNAL_UNKNOWN_ERROR",
            (2, 2),
            id="camera-share-status-unknown-code",
        ),
        *[
            pytest.param(
                DeviceFamily.SmartTapoPlug,
                {"share": share},
                {},
                KasaException,
                match,
                (1, 1),
                id=f"share-{name}",
            )
            for share, match, name in [
                ({"dev_confirm": ABSENT}, "missing dev_confirm", "no-confirmation"),
                ({"dev_confirm": "wrong"}, "invalid dev_confirm", "wrong-confirmation"),
                (
                    {"dev_confirm": str.swapcase},
                    "invalid dev_confirm",
                    "confirmation-in-other-case",
                ),
                (
                    {"stok": ABSENT, "sessionId": "SESSIONID"},
                    "missing stok",
                    "no-session",
                ),
                ({"start_seq": ABSENT}, "missing start_seq", "no-sequence"),
                ({"start_seq": "bad"}, "invalid start_seq", "bad-sequence"),
                ({"start_seq": -1}, "invalid start_seq", "negative-sequence"),
                ({"start_seq": 2**32}, "invalid start_seq", "overflow-sequence"),
            ]
        ],
    ],
)
async def test_login_errors(
    mocker: MockerFixture,
    family: DeviceFamily,
    device_kwargs: dict[str, Any],
    transport_kwargs: dict[str, Any],
    error: type[Exception],
    match: str,
    calls: tuple[int, int],
) -> None:
    device = _patch(mocker, MockTpapDevice(family, **device_kwargs))
    transport = _transport(family, device=device, **transport_kwargs)

    with pytest.raises(error, match=match):
        await transport.perform_handshake()

    assert transport._encryption_session is None
    assert device.calls == Counter(pake_register=calls[0], pake_share=calls[1])


MALFORMED_REGISTER = [
    ({"dev_random": "A"}, "random-base64"),
    ({"dev_salt": "A"}, "salt-base64"),
    ({"dev_share": "A"}, "share-base64"),
    ({"dev_salt": "é"}, "salt-not-ascii"),
    ({"dev_share": _b64(b"\x04" + bytes(64))}, "invalid-point"),
    ({"dev_random": lambda value: value + "!"}, "random-not-base64"),
    ({"dev_salt": lambda value: value + "!"}, "salt-not-base64"),
    ({"dev_share": lambda value: value + "!"}, "share-not-base64"),
]


@pytest.mark.parametrize(
    (
        "family",
        "protocol_class",
        "device_kwargs",
        "tpap",
        "match",
        "registers",
        "recovers",
    ),
    [
        # Malformed SPAKE2+ data fails locally, then a fresh login can recover
        *[
            pytest.param(
                family,
                protocol_class,
                {"register": register},
                ABSENT,
                "invalid values",
                candidates,
                True,
                id=f"{protocol_class.__name__}-{name}",
            )
            for register, name in MALFORMED_REGISTER
            for protocol_class, family, candidates in [
                (SmartProtocol, DeviceFamily.SmartTapoPlug, 1),
                (IotProtocol, DeviceFamily.IotSmartBulb, 1),
                (SmartCamProtocol, DeviceFamily.SmartIpCamera, 1),
            ]
        ],
        *[
            pytest.param(
                DeviceFamily.SmartTapoPlug,
                protocol_class,
                {"register": {"extra_crypt": {"type": 2, "params": {}}}},
                ABSENT,
                "invalid extra_crypt type",
                1,
                True,
                id=f"{protocol_class.__name__}-extra-crypt-type",
            )
            for protocol_class in [SmartProtocol, IotProtocol]
        ],
        # The register reply can ask for the MAC, which the share then needs
        *[
            pytest.param(
                family,
                SmartProtocol,
                {"extra_crypt": MAC_SHADOW},
                _discovered(mac=mac),
                "MAC",
                1,
                False,
                id=f"{family.value}-mac-shadow-{mac}",
            )
            for family in [DeviceFamily.SmartTapoPlug, DeviceFamily.IotSmartBulb]
            for mac in [None, "invalid-mac"]
        ],
    ],
)
async def test_login_errors_through_the_protocol(
    mocker: MockerFixture,
    family: DeviceFamily,
    protocol_class: type[SmartProtocol] | type[IotProtocol],
    device_kwargs: dict[str, Any],
    tpap: Any,
    match: str,
    registers: int,
    recovers: bool,
) -> None:
    device_kwargs = {
        **device_kwargs,
        "register": dict(device_kwargs.get("register", {})),
    }
    device = _patch(mocker, MockTpapDevice(family, **device_kwargs))
    transport = _transport(family, tpap=tpap, device=device)
    protocol = protocol_class(transport=transport)
    reset = mocker.spy(transport, "reset")
    close = mocker.spy(transport._http_client, "close")

    try:
        with pytest.raises(KasaException, match=match):
            await protocol.query(DUMMY_QUERY, retry_count=5)

        reset.assert_awaited_once()
        assert transport._encryption_session is None
        assert transport._shared_key is None
        assert transport._user_random is None
        assert transport._ssl_context is None
        assert device.calls == Counter(pake_register=registers)
        assert device.failed_attempts == 0

        if recovers:
            device.register.clear()
            if protocol_class is SmartCamProtocol:
                assert await transport.send(json_dumps(DUMMY_QUERY)) == DEVICE_RESPONSE
            else:
                assert await protocol.query(DUMMY_QUERY)
            assert device.calls["pake_share"] == 1
            assert device.failed_attempts == 0
    finally:
        await protocol.close()

    close.assert_awaited_once()
    assert transport._encryption_session is None
    assert transport._shared_key is None


@pytest.mark.parametrize(
    ("family", "protocol_class", "step", "reply", "match"),
    [
        *[
            pytest.param(
                DeviceFamily.SmartTapoPlug,
                SmartProtocol,
                step,
                reply,
                match,
                id=f"{step}-{name}",
            )
            for step in ["pake_register", "pake_share"]
            for reply, match, name in [
                (LOCKED, "Device blocked for 1800 seconds", "locked-minutes"),
                (
                    {
                        "error_code": -2101,
                        "error_info": {"lockedMinute": 0, "remainAttempts": 0},
                    },
                    r"^Device blocked \(error_code",
                    "no-attempts-left",
                ),
                (
                    {
                        "error_code": -2101,
                        "error_info": {
                            "lockedMinute": "unknown",
                            "remainAttempts": "0",
                        },
                    },
                    r"^Device blocked \(error_code",
                    "values-as-text",
                ),
            ]
        ],
        # A locked camera tries no other password hash
        pytest.param(
            DeviceFamily.SmartIpCamera,
            SmartCamProtocol,
            "pake_share",
            LOCKED,
            "Device blocked",
            id="camera",
        ),
        # The same lockout with an error status
        pytest.param(
            DeviceFamily.SmartIpCamera,
            SmartCamProtocol,
            "pake_share",
            (500, LOCKED),
            "Device blocked",
            id="camera-http-500",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            SmartProtocol,
            "pake_register",
            (500, LOCKED),
            "Device blocked",
            id="pake_register-http-500",
        ),
    ],
)
async def test_locked_device(
    mocker: MockerFixture,
    family: DeviceFamily,
    protocol_class: type[SmartProtocol] | type[IotProtocol],
    step: str,
    reply: dict[str, Any] | tuple[int, dict[str, Any]],
    match: str,
) -> None:
    device = _patch(mocker, MockTpapDevice(family, replies={step: reply}))
    protocol = protocol_class(transport=_transport(family, device=device))

    with pytest.raises(DeviceError, match=match) as exc_info:
        await protocol.query(DUMMY_QUERY)

    assert exc_info.value.error_code is SmartErrorCode.DEVICE_BLOCKED
    assert device.calls[step] == 1


@pytest.mark.parametrize(
    ("family", "protocol_class"),
    [
        pytest.param(DeviceFamily.SmartTapoPlug, SmartProtocol, id="smart"),
        pytest.param(DeviceFamily.IotSmartBulb, IotProtocol, id="iot"),
        pytest.param(DeviceFamily.SmartIpCamera, SmartCamProtocol, id="camera"),
    ],
)
@pytest.mark.parametrize(
    ("step", "calls"),
    [
        # The device may have counted the proof, so none is sent again
        pytest.param("pake_share", Counter(pake_register=1, pake_share=1), id="share"),
        # No proof was sent, so the protocol tries again
        pytest.param("pake_register", Counter(pake_register=4), id="register"),
    ],
)
async def test_unanswered_login_step(
    mocker: MockerFixture,
    family: DeviceFamily,
    protocol_class: type[SmartProtocol] | type[IotProtocol],
    step: str,
    calls: Counter[str],
) -> None:
    device = MockTpapDevice(family)
    answer = device.post

    async def post(url: URL, **kwargs: Any) -> MockTpapDevice._mock_response:
        response = await answer(url, **kwargs)
        if kwargs["json"]["params"]["sub_method"] == step:
            raise TimeoutError  # the device acted on it, its answer is lost
        return response

    mocker.patch.object(aiohttp.ClientSession, "post", side_effect=post)
    transport = _transport(family, credentials=Credentials(MOCK_USER, "wrong"))
    protocol = protocol_class(transport=transport)

    try:
        with pytest.raises(KasaException):
            await protocol.query(DUMMY_QUERY)
    finally:
        await protocol.close()

    assert device.calls == calls
    assert device.failed_attempts == calls["pake_share"]


@pytest.mark.parametrize("protocol_class", [SmartProtocol, IotProtocol])
@pytest.mark.parametrize(
    ("reply", "step"),
    [
        pytest.param({"ds_replies": [(200, {"error_code": [1]})]}, None, id="ds-200"),
        pytest.param({"ds_replies": [(500, b'{"err_code": [1]}')]}, None, id="ds-500"),
        # What the stdlib JSON reader makes of 1e309
        pytest.param({}, "pake_register", id="iterations-infinity"),
    ],
)
async def test_unreadable_number_is_a_library_error(
    mocker: MockerFixture,
    protocol_class: type[SmartProtocol] | type[IotProtocol],
    reply: dict[str, Any],
    step: str | None,
) -> None:
    device = _patch(mocker, MockTpapDevice(**reply))
    transport = _transport(device=device)
    answer = transport._http_client.post

    async def post(url: URL, **kwargs: Any) -> tuple[int, Any]:
        status, data = await answer(url, **kwargs)
        if step and kwargs["json"]["params"]["sub_method"] == step:
            cast(dict[str, Any], data)["result"]["iterations"] = float("inf")
        return status, data

    mocker.patch.object(transport._http_client, "post", side_effect=post)
    protocol = protocol_class(transport=transport)
    reset = mocker.spy(transport, "reset")

    try:
        with pytest.raises(KasaException):
            await protocol.query(DUMMY_QUERY, retry_count=0)

        reset.assert_awaited_once()
        assert transport._encryption_session is None
        assert transport._user_random is None
    finally:
        await protocol.close()


@pytest.mark.parametrize("protocol_class", [SmartProtocol, IotProtocol])
async def test_locked_device_in_a_session(
    mocker: MockerFixture, protocol_class: type[SmartProtocol] | type[IotProtocol]
) -> None:
    # As a locked KH100 answers every step: the protocol logs in again once,
    # pake_register reports the lockout, and no pake_share is sent
    mocker.patch.object(protocol_class, "BACKOFF_SECONDS_AFTER_TIMEOUT", 0)
    locked = {
        "error_code": SmartErrorCode.ACCOUNT_ERROR.value,
        "error_info": {"lockedMinute": 30, "failedAttempts": 15, "remainAttempts": 0},
    }
    device = _patch(
        mocker,
        MockTpapDevice(
            ds_replies=[(500, locked)], replies={"pake_register": [None, locked]}
        ),
    )
    protocol = protocol_class(transport=_transport(device=device))

    with pytest.raises(DeviceError, match="Device blocked") as exc_info:
        await protocol.query(DUMMY_QUERY)

    assert exc_info.value.error_code is SmartErrorCode.DEVICE_BLOCKED
    assert device.calls["pake_register"] == 2
    assert device.calls["pake_share"] == 1
    assert device.calls["request"] == 1


@pytest.mark.parametrize(
    ("family", "device_kwargs", "protocol_class", "error", "calls", "log"),
    [
        # The device counts each refused login, so neither layer repeats one
        pytest.param(
            DeviceFamily.SmartTapoHub,
            {"password": "other"},
            SmartProtocol,
            AuthenticationError,
            (1, 1),
            None,
            id="wrong-password",
        ),
        pytest.param(
            DeviceFamily.SmartTapoHub,
            {"replies": {"pake_share": {"error_code": -40401}}},
            SmartProtocol,
            DeviceError,
            (1, 1),
            None,
            id="retryable-code-at-share",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            {"password": "other"},
            SmartCamProtocol,
            AuthenticationError,
            (2, 2),
            "All 2 credential candidates failed",
            id="camera-wrong-password",
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            {"password": "other"},
            IotProtocol,
            AuthenticationError,
            (1, 1),
            None,
            id="kasa-iot-wrong-password",
        ),
        # Like the Tapo app's camera client, a camera goes on to its next hash
        pytest.param(
            DeviceFamily.SmartIpCamera,
            {
                "passcodes": {"userpw": tpaptransport._sha256_hex_upper(MOCK_PWD)},
                "replies": {"pake_register": [RETRYABLE]},
            },
            None,
            None,
            (2, 1),
            None,
            id="camera-next-hash-after-a-retryable-error",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            {"replies": {"pake_register": RETRYABLE}},
            None,
            _RetryableError,
            (2, 0),
            None,
            id="camera-retryable-error-after-the-last-hash",
        ),
        # Other devices leave a retryable error to the protocol
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            {"replies": {"pake_register": RETRYABLE}},
            None,
            _RetryableError,
            (1, 0),
            None,
            id="retryable-error-to-the-protocol",
        ),
    ],
)
async def test_login_retries(
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    family: DeviceFamily,
    device_kwargs: dict[str, Any],
    protocol_class: type[SmartProtocol] | type[IotProtocol] | None,
    error: type[Exception] | None,
    calls: tuple[int, int],
    log: str | None,
) -> None:
    device = _patch(mocker, MockTpapDevice(family, **device_kwargs))
    transport = _transport(family, device=device)
    login = (
        protocol_class(transport=transport).query(DUMMY_QUERY)
        if protocol_class
        else transport.perform_handshake()
    )

    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(error) if error else nullcontext(),
    ):
        await login

    assert (device.calls["pake_register"], device.calls["pake_share"]) == calls
    if error is None:
        assert transport._encryption_session is not None
    if log:
        assert log in caplog.text


async def test_login_retries_stop_at_a_connection_error(
    mocker: MockerFixture,
) -> None:
    # A network error is not the device's answer, so no other hash is tried
    post = mocker.patch.object(
        aiohttp.ClientSession,
        "post",
        side_effect=aiohttp.ClientOSError("unreachable"),
    )
    transport = _transport(DeviceFamily.SmartIpCamera)

    with pytest.raises(_ConnectionError):
        await transport.perform_handshake()

    assert post.call_count == 1


@pytest.mark.parametrize(
    ("family", "tls", "dac", "pake", "with_ica", "asked"),
    [
        pytest.param(
            DeviceFamily.SmartTapoPlug, 0, True, [0], False, True, id="tapo-pake-0"
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug, 0, True, [5], False, True, id="tapo-pake-5"
        ),
        pytest.param(
            DeviceFamily.SmartKasaPlug,
            0,
            True,
            [2],
            False,
            False,
            id="tapo-pake-2-kp125m",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug, 0, True, [0, 2], False, True, id="tapo-pake-0-2"
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug, 0, False, [0], False, False, id="no-dac"
        ),
        pytest.param(DeviceFamily.SmartTapoPlug, 1, True, [0], False, False, id="tls"),
        pytest.param(
            DeviceFamily.IotSmartBulb, 0, True, [0], False, True, id="kasa-pake-0"
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb, 0, True, [5], False, False, id="kasa-pake-5"
        ),
        pytest.param(
            DeviceFamily.IotSmartBulb,
            0,
            True,
            [2],
            False,
            False,
            id="kasa-pake-2-kl420l5",
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac, 0, True, [0], False, True, id="vacuum-pake-0"
        ),
        pytest.param(
            DeviceFamily.SmartTapoRobovac,
            0,
            True,
            [5],
            False,
            False,
            id="vacuum-pake-5",
        ),
        pytest.param(
            DeviceFamily.SmartIpCamera, 0, True, [0], False, False, id="camera"
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            0,
            True,
            [0],
            True,
            True,
            id="with-intermediate-certificate",
        ),
    ],
)
async def test_dac(
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    family: DeviceFamily,
    tls: int,
    dac: bool,
    pake: list[int],
    with_ica: bool,
    asked: bool,
) -> None:
    chain = DacChain(with_ica=with_ica)
    root = chain.root.public_bytes(serialization.Encoding.PEM).decode()
    monkeypatch.setattr(tpaptransport, "_TPAP_ROOT_CA_PEM", root)
    device = _patch(
        mocker,
        MockTpapDevice(family, tls=tls, dac=dac, pake=pake, dac_chain=chain),
    )
    transport = _transport(family, tpap=_discovered(tls, dac=dac, pake=pake))

    await transport.perform_handshake()

    assert ("dac_nonce" in device.params["pake_share"][0]) is asked
    assert transport._encryption_session is not None


async def test_dac_in_band(mocker: MockerFixture, dac_chain: DacChain) -> None:
    # Read as no attestation, the default passcode would be encoded as
    # extra_crypt says, which an attesting device refuses
    device = MockTpapDevice(pake=[0], dac=True, dac_chain=dac_chain)
    _patch(mocker, device)
    verify_dac = mocker.spy(tpaptransport, "_verify_dac")
    transport = _transport(tpap=None)

    assert await transport.send(json_dumps(DUMMY_QUERY)) == DEVICE_RESPONSE

    assert device.calls == Counter(discover=1, pake_register=1, pake_share=1, request=1)
    assert device.params["pake_register"][0]["passcode_type"] == "default_userpw"
    assert "dac_nonce" in device.params["pake_share"][0]
    verify_dac.assert_called_once()
    assert transport._tpap is not None
    assert transport._tpap.dac is True


@pytest.mark.parametrize(
    ("share", "trusted", "match"),
    [
        pytest.param({"dac_ca": ABSENT}, True, "no certificate or proof", id="no-cert"),
        pytest.param(
            {"dac_proof": ABSENT}, True, "no certificate or proof", id="no-proof"
        ),
        pytest.param(
            {"dac_proof": 1}, True, "Invalid base64-encoded string", id="proof-not-text"
        ),
        pytest.param(
            {"dac_proof": _b64(b"\x30\x06\x02\x01\x01\x02\x01\x01")},
            True,
            "invalid proof signature",
            id="wrong-signature",
        ),
        pytest.param(
            {"dac_ca": "not a certificate"},
            True,
            "invalid certificate value",
            id="bad-certificate",
        ),
        pytest.param({"dac_proof": "not base64!"}, True, "", id="proof-not-base64"),
        # A DAC that TP-Link's device root CA did not issue
        pytest.param(
            {}, False, "certificate chain verification failed", id="another-root"
        ),
    ],
)
async def test_dac_errors(
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    share: dict[str, Any],
    trusted: bool,
    match: str,
) -> None:
    chain = DacChain()
    if trusted:
        root = chain.root.public_bytes(serialization.Encoding.PEM).decode()
        monkeypatch.setattr(tpaptransport, "_TPAP_ROOT_CA_PEM", root)
    device = _patch(
        mocker, MockTpapDevice(dac=True, pake=[0], dac_chain=chain, share=share)
    )
    transport = _transport(tpap=_discovered(dac=True, pake=[0]))

    with pytest.raises(
        KasaException, match=f"Error trying to verify device {HOST} DAC: {match}"
    ):
        await transport.perform_handshake()

    assert transport._encryption_session is None
    assert device.calls["pake_share"] == 1


async def test_send(mocker: MockerFixture) -> None:
    device = _patch(mocker, MockTpapDevice(start_seq=7))
    transport = _transport(device=device)

    # Concurrent requests log in once
    assert await asyncio.gather(
        transport.send(json_dumps(DUMMY_QUERY)),
        transport.send(json_dumps(DUMMY_QUERY)),
    ) == [DEVICE_RESPONSE, DEVICE_RESPONSE]
    assert await transport.send(json_dumps({"other": {}})) == DEVICE_RESPONSE

    assert device.calls == Counter(pake_register=1, pake_share=1, request=3)
    assert device.last_request == {"other": {}}


@pytest.mark.parametrize(
    ("family", "protocol_class", "response"),
    [
        pytest.param(DeviceFamily.SmartTapoPlug, SmartProtocol, None, id="smart"),
        pytest.param(
            DeviceFamily.SmartIpCamera,
            SmartCamProtocol,
            {
                "error_code": 0,
                "result": {
                    "responses": [
                        {"method": "foobar", "error_code": 0, "result": {"a": 1}}
                    ]
                },
            },
            id="smartcam",
        ),
        pytest.param(DeviceFamily.IotSmartBulb, IotProtocol, None, id="iot"),
    ],
)
async def test_query(
    mocker: MockerFixture,
    family: DeviceFamily,
    protocol_class: type[SmartProtocol] | type[IotProtocol],
    response: dict[str, Any] | None,
) -> None:
    device = _patch(mocker, MockTpapDevice(family, response=response))
    protocol = protocol_class(transport=_transport(family, device=device))

    assert await protocol.query(DUMMY_QUERY)

    assert device.calls["request"] == 1


@pytest.mark.parametrize(
    ("device_kwargs", "error", "match", "keeps_session"),
    [
        *[
            pytest.param(
                {"ds_replies": [(500, body)]},
                KasaException,
                "responded with 500 to request",
                True,
                id=f"status-{name}",
            )
            for body, name in [
                (b'{"error_code": -1}', "other-code"),
                (b"not json", "not-json"),
                (b"[1]", "json-not-an-object"),
                (b"", "empty"),
            ]
        ],
        pytest.param(
            {"ds_replies": [(200, {"error_code": -40413})]},
            _RetryableError,
            "INVALID_NONCE",
            True,
            id="plain-retryable",
        ),
        pytest.param(
            {"ds_replies": [(200, {"error_code": -1002})]},
            DeviceError,
            "UNKNOWN_METHOD_ERROR",
            True,
            id="plain-device-error",
        ),
        pytest.param(
            {"ds_replies": [(200, {"error_code": -1501})]},
            AuthenticationError,
            "LOGIN_ERROR",
            False,
            id="plain-authentication-error",
        ),
        # Only an encrypted reply is the device's answer
        pytest.param(
            {"ds_replies": [(200, {"error_code": 0, "result": {"plain": True}})]},
            KasaException,
            "sent an unencrypted response",
            True,
            id="plain-success",
        ),
        pytest.param(
            {"ds_replies": [(200, {"result": {"plain": True}})]},
            KasaException,
            "sent an unencrypted response",
            True,
            id="plain-without-error-code",
        ),
        pytest.param(
            {"ds_replies": [(200, b"\x00\x00\x00\x01private")]},
            KasaException,
            r"^Device 127\.0\.0\.1 sent a response that is not a TPAP message "
            r"\(11 bytes\) to request with seq \d+$",
            True,
            id="too-short",
        ),
        pytest.param(
            {"ds_replies": [(200, b"\x00\x00\x00\x01" + bytes(32))]},
            KasaException,
            "invalid signature for request with seq",
            True,
            id="not-decryptable",
        ),
        pytest.param(
            {"response": b"[1]"},
            KasaException,
            "unexpected TPAP response to request with seq",
            True,
            id="not-an-object",
        ),
    ],
)
async def test_send_errors(
    mocker: MockerFixture,
    device_kwargs: dict[str, Any],
    error: type[Exception],
    match: str,
    keeps_session: bool,
) -> None:
    device = _patch(mocker, MockTpapDevice(**device_kwargs))
    transport = _transport(device=device)

    with pytest.raises(error, match=match):
        await transport.send(json_dumps(DUMMY_QUERY))

    assert (transport._encryption_session is not None) is keeps_session
    device.response = DEVICE_RESPONSE
    assert await transport.send(json_dumps(DUMMY_QUERY)) == DEVICE_RESPONSE
    assert device.calls["pake_share"] == (1 if keeps_session else 2)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"private-device-reply", id="invalid-json"),
        pytest.param(b"\xffprivate-device-reply", id="invalid-utf8"),
    ],
)
@pytest.mark.parametrize("protocol_class", [SmartProtocol, IotProtocol])
async def test_malformed_encrypted_reply_is_reset_without_protocol_retries(
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    body: bytes,
    protocol_class: type[SmartProtocol] | type[IotProtocol],
) -> None:
    """Authenticated malformed JSON is a library error, with normal cleanup."""
    caplog.set_level(logging.DEBUG, logger="kasa")
    device = _patch(mocker, MockTpapDevice(response=body))
    transport = _transport(device=device)
    protocol = protocol_class(transport=transport)
    reset = mocker.spy(transport, "reset")
    close = mocker.spy(transport._http_client, "close")

    try:
        with pytest.raises(
            KasaException, match="unexpected TPAP response to request with seq"
        ) as exc:
            await protocol.query(DUMMY_QUERY)

        assert "private-device-reply" not in str(exc.value)
        assert "private-device-reply" not in caplog.text
        reset.assert_awaited_once()
        assert transport._encryption_session is None
        assert transport._shared_key is None
        assert transport._ssl_context is None
        assert device.calls["pake_register"] == 1
        assert device.calls["pake_share"] == 1
        assert device.calls["request"] == 1
        assert device.failed_attempts == 0

        device.response = DEVICE_RESPONSE
        assert await protocol.query(DUMMY_QUERY)
        assert device.calls["pake_share"] == 2
        assert device.calls["request"] == 2
    finally:
        await protocol.close()

    close.assert_awaited_once()
    assert transport._encryption_session is None
    assert transport._shared_key is None


async def test_send_while_the_session_drops(mocker: MockerFixture) -> None:
    # A request that waited while another one lost the session is not sent
    device = _patch(
        mocker, MockTpapDevice(ds_replies=[(500, b'{"error_code": -2402}')])
    )
    transport = _transport(device=device)
    await transport.perform_handshake()

    results: list[Any] = await asyncio.gather(
        transport.send(json_dumps(DUMMY_QUERY)),
        transport.send(json_dumps(DUMMY_QUERY)),
        return_exceptions=True,
    )
    first, second = results

    assert isinstance(first, _RetryableError)
    assert isinstance(second, KasaException)
    assert "has no established TPAP session" in str(second)
    assert device.calls["request"] == 1


SESSION_LOST = [
    pytest.param(500, b'{"error_code": -40420}', id="http-40420"),
    pytest.param(500, b'{"error_code": -40421}', id="http-40421"),
    pytest.param(500, b'{"err_code": -2402}', id="http-err_code-2402"),
    pytest.param(500, b'{"error_code": -2101}', id="http-2101"),
    pytest.param(200, {"error_code": -2402}, id="plain-reply-2402"),
    pytest.param(500, b'{"error_code": -40401}', id="http-40401"),
    pytest.param(200, {"error_code": -40401}, id="plain-reply-40401"),
]


@pytest.mark.parametrize(("status", "body"), SESSION_LOST)
async def test_session_lost(mocker: MockerFixture, status: int, body: Any) -> None:
    device = _patch(mocker, MockTpapDevice(ds_replies=[(status, body)]))
    transport = _transport(device=device)
    await transport.perform_handshake()

    with pytest.raises(_RetryableError, match="session expired") as exc_info:
        await transport.send(json_dumps(DUMMY_QUERY))

    # The device's code, by its name
    reply = json_loads(body) if isinstance(body, bytes) else body
    sent = reply.get("error_code", reply.get("err_code"))
    assert exc_info.value.error_code is SmartErrorCode(sent)
    assert transport._encryption_session is None
    assert device.calls["request"] == 1


@pytest.mark.parametrize(
    ("status", "body", "losses"),
    [
        *[pytest.param(*param.values, 1, id=param.id) for param in SESSION_LOST],
        # Like the other transports, every retry of the protocol logs in again,
        # each time with the right password
        pytest.param(
            500,
            {"error_code": SmartErrorCode.TPAP_INVALID_ARG.value},
            4,
            id="every-retry-loses-it",
        ),
    ],
)
@pytest.mark.parametrize("protocol_class", [SmartProtocol, IotProtocol])
async def test_session_lost_through_the_protocol(
    mocker: MockerFixture,
    protocol_class: type[SmartProtocol] | type[IotProtocol],
    status: int,
    body: Any,
    losses: int,
) -> None:
    mocker.patch.object(protocol_class, "BACKOFF_SECONDS_AFTER_TIMEOUT", 0)
    device = _patch(mocker, MockTpapDevice(ds_replies=[(status, body)] * losses))
    protocol = protocol_class(transport=_transport(device=device))

    if losses > 3:
        with pytest.raises(_RetryableError, match="session expired"):
            await protocol.query(DUMMY_QUERY)
    else:
        assert await protocol.query(DUMMY_QUERY)

    logins = min(losses, 3) + 1
    assert device.calls["pake_share"] == logins
    assert device.calls["request"] == logins
    assert device.failed_attempts == 0


async def test_reset_and_close(mocker: MockerFixture) -> None:
    device = _patch(mocker, MockTpapDevice(tls=2, port=4567))
    transport = _transport(device=device)
    await transport.perform_handshake()

    await transport.reset()

    # A reset keeps the login values
    assert transport._encryption_session is None
    assert str(transport._app_url) == "https://127.0.0.1:4567"
    await transport.perform_handshake()
    assert str(device.urls[-1]) == str(URL("https://127.0.0.1:4567/"))

    close = mocker.patch.object(HttpClient, "close")
    await transport.close()

    assert transport._encryption_session is None
    close.assert_awaited_once()


async def test_connection_logging(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # Like KLAP, the debug log shows every step of a connection, no secrets
    _patch(mocker, MockTpapDevice(password=SECRET_PWD))
    transport = _transport(credentials=Credentials(MOCK_USER, SECRET_PWD))

    with caplog.at_level(logging.DEBUG, logger="kasa.transports.tpaptransport"):
        await transport.send(json_dumps(DUMMY_QUERY))

    messages = [record.getMessage() for record in caplog.records]
    expected = [
        "Starting handshake with 127.0.0.1",
        "Using the TPAP login settings",
        "tls 0, port 80, pake [2], dac False",
        "TPAP pake_register posted at",
        "TPAP pake_register success at",
        "TPAP pake_share posted at",
        "Credentials match (candidate 1/1)",
        "Handshake with 127.0.0.1 complete",
        "Device 127.0.0.1 query posted Host is 127.0.0.1, Sequence is 1",
        "Device 127.0.0.1 query response received",
    ]
    for text in expected:
        assert any(text in message for message in messages), text
    assert "Response status is 200" in caplog.text
    assert SECRET_PWD not in caplog.text
    assert MOCK_MAC not in caplog.text


def _ssl_aes_hash() -> str | None:
    config = DeviceConfig(HOST, credentials=CREDENTIALS)
    config.connection_type.device_family = DeviceFamily.SmartIpCamera
    config.connection_type.https = True
    return SslAesTransport(config=config).credentials_hash


@pytest.mark.parametrize(
    ("family", "credentials", "credentials_hash", "expected", "expected_hash"),
    [
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            CREDENTIALS,
            None,
            CREDENTIALS,
            {"un": MOCK_USER, "pwd": MOCK_PWD},
            id="credentials",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            None,
            lambda: _transport().credentials_hash,
            CREDENTIALS,
            {"un": MOCK_USER, "pwd": MOCK_PWD},
            id="stored-hash",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            None,
            lambda: "not-base64-json",
            ABSENT,
            None,
            id="malformed-hash",
        ),
        # A camera moving from SslAesTransport to TPAP keeps its credentials
        pytest.param(
            DeviceFamily.SmartIpCamera,
            None,
            _ssl_aes_hash,
            CREDENTIALS,
            ABSENT,
            id="ssl-aes-hash",
        ),
        # As the other transports: without credentials or a hash, empty ones
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            None,
            None,
            Credentials(),
            None,
            id="no-credentials",
        ),
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            Credentials(None, MOCK_PWD),  # type: ignore[arg-type]
            None,
            Credentials(),
            None,
            id="no-user",
        ),
        # With a stored hash the given credentials are kept, as they were
        pytest.param(
            DeviceFamily.SmartTapoPlug,
            Credentials(None, MOCK_PWD),  # type: ignore[arg-type]
            lambda: _transport().credentials_hash,
            Credentials(None, MOCK_PWD),  # type: ignore[arg-type]
            {"un": MOCK_USER, "pwd": MOCK_PWD},
            id="stored-hash-and-no-user",
        ),
    ],
)
async def test_credentials_hash(
    family: DeviceFamily,
    credentials: Credentials | None,
    credentials_hash: Callable[[], str | None] | None,
    expected: Any,
    expected_hash: Any,
) -> None:
    transport = _transport(
        family,
        credentials=credentials,
        credentials_hash=credentials_hash() if credentials_hash else None,
    )

    if expected is not ABSENT:
        assert transport._credentials == expected
    if expected_hash is None:
        assert transport.credentials_hash is None
    elif expected_hash is not ABSENT:
        assert transport.credentials_hash is not None
        assert json.loads(base64.b64decode(transport.credentials_hash)) == expected_hash
    assert transport._config.credentials == credentials
    if credentials_hash and credentials is None:
        assert "credentials" not in transport._config.to_dict()
    device = SmartDevice(HOST, protocol=SmartProtocol(transport=transport))
    if expected == Credentials():
        assert device.credentials == Credentials()


@pytest.mark.parametrize(
    ("credentials", "stored_hash", "tpap", "error", "register"),
    [
        pytest.param(None, True, _discovered(), None, {}, id="stored-hash"),
        pytest.param(
            Credentials(None, MOCK_PWD),  # type: ignore[arg-type]
            True,
            _discovered(),
            None,
            {},
            id="stored-hash-and-no-user",
        ),
        # With pake 2 and no password there is nothing to log in with
        pytest.param(
            None,
            False,
            _discovered(),
            "Credentials must be supplied",
            {},
            id="no-password",
        ),
    ],
)
async def test_login_with_stored_credentials(
    mocker: MockerFixture,
    credentials: Credentials | None,
    stored_hash: bool,
    tpap: TpapParameters,
    error: str | None,
    register: dict[str, Any],
) -> None:
    credentials_hash = _transport().credentials_hash if stored_hash else None
    device = _patch(mocker, MockTpapDevice())
    transport = _transport(
        credentials=credentials, credentials_hash=credentials_hash, tpap=tpap
    )

    if error:
        with pytest.raises(AuthenticationError, match=error):
            await transport.send(json_dumps(DUMMY_QUERY))
        assert not device.calls
        return

    assert await transport.send(json_dumps(DUMMY_QUERY)) == DEVICE_RESPONSE
    assert device.calls["pake_share"] == 1
    assert device.params["pake_register"][0].items() >= register.items()
    assert transport.credentials_hash == credentials_hash
    assert transport._encryption_session is not None


async def test_credentials_hash_from_klap(mocker: MockerFixture) -> None:
    # A KLAP hash is one way, so update() refuses before any request
    device = _patch(mocker, MockTpapDevice())
    klap_hash = KlapTransportV2(
        config=DeviceConfig(HOST, credentials=CREDENTIALS)
    ).credentials_hash
    transport = _transport(credentials=None, credentials_hash=klap_hash, device=device)
    dev = SmartDevice(HOST, protocol=SmartProtocol(transport=transport))

    with pytest.raises(AuthenticationError):
        await dev.update()

    assert transport.credentials_hash is None
    assert not device.calls


async def test_unbound_device_updates_without_credentials(
    mocker: MockerFixture,
) -> None:
    fixture = "HS200(US)_5.26_1.4.0.json"
    backend = FakeSmartTransport(json.loads(load_fixture("smart", fixture)), fixture)
    device = _patch(
        mocker, MockTpapDevice(DeviceFamily.SmartKasaSwitch, pake=[0], backend=backend)
    )
    transport = _transport(
        DeviceFamily.SmartKasaSwitch,
        credentials=None,
        tpap=_discovered(0, pake=[0], owner=""),
    )
    smart_device = SmartDevice(HOST, protocol=SmartProtocol(transport=transport))

    try:
        await smart_device.update()
    finally:
        await smart_device.protocol.close()

    assert smart_device.model == "HS200"
    assert device.params["pake_register"][0]["passcode_type"] == "default_userpw"
    assert device.calls["pake_share"] == 1


@pytest.mark.parametrize(
    ("family", "https", "http_port", "port"),
    [
        pytest.param(DeviceFamily.SmartTapoPlug, False, None, 80, id="http"),
        pytest.param(DeviceFamily.SmartTapoPlug, False, 8080, 8080, id="http-port"),
        pytest.param(DeviceFamily.SmartTapoRobovac, True, None, 4433, id="https"),
        pytest.param(DeviceFamily.SmartIpCamera, True, None, 443, id="camera"),
        pytest.param(
            DeviceFamily.SmartIpCamera, False, None, 443, id="camera-without-https"
        ),
        pytest.param(DeviceFamily.SmartTapoHub, True, None, 443, id="camera-hub"),
        pytest.param(DeviceFamily.SmartTapoHub, False, None, 80, id="hub"),
    ],
)
async def test_default_port(
    family: DeviceFamily, https: bool, http_port: int | None, port: int
) -> None:
    assert _transport(family, https=https, http_port=http_port).default_port == port


async def test_port_override(mocker: MockerFixture) -> None:
    device = _patch(mocker, MockTpapDevice(port=80))
    transport = _transport(port_override=8080, device=device)

    await transport.perform_handshake()

    assert device.calls["discover"] == 0
    assert {str(url) for url in device.urls} == {str(URL("http://127.0.0.1:8080/"))}


@pytest.mark.parametrize(
    ("family", "tls", "mac", "scheme", "context"),
    [
        # The Tapo IoT client: https only for tls 1 and 2, verified only at 2
        (DeviceFamily.SmartTapoPlug, 0, MOCK_MAC, "http", False),
        (DeviceFamily.SmartTapoPlug, 1, MOCK_MAC, "https", "shared"),
        (DeviceFamily.SmartTapoPlug, 2, MOCK_MAC, "https", "verified"),
        (DeviceFamily.SmartTapoPlug, 3, None, "http", False),
        (DeviceFamily.SmartKasaSwitch, 3, MOCK_MAC, "http", False),
        # The vacuum client: the same TLS modes
        (DeviceFamily.SmartTapoRobovac, 0, MOCK_MAC, "http", False),
        (DeviceFamily.SmartTapoRobovac, 1, MOCK_MAC, "https", "shared"),
        (DeviceFamily.SmartTapoRobovac, 2, MOCK_MAC, "https", "verified"),
        (DeviceFamily.SmartTapoRobovac, 3, None, "http", False),
        # The Kasa client: https for any tls but 0, verified from 2 on
        (DeviceFamily.IotSmartBulb, 0, MOCK_MAC, "http", False),
        (DeviceFamily.IotSmartBulb, 1, MOCK_MAC, "https", "shared"),
        (DeviceFamily.IotSmartBulb, 2, MOCK_MAC, "https", "verified"),
        (DeviceFamily.IotSmartBulb, 3, MOCK_MAC, "https", "verified"),
        # The camera client: always https, verified only at 2
        (DeviceFamily.SmartIpCamera, 0, MOCK_MAC, "https", "shared"),
        (DeviceFamily.SmartIpCamera, 1, MOCK_MAC, "https", "shared"),
        (DeviceFamily.SmartIpCamera, 2, MOCK_MAC, "https", "verified"),
        (DeviceFamily.SmartIpCamera, 3, None, "https", "shared"),
    ],
)
async def test_tls_modes(
    mocker: MockerFixture,
    family: DeviceFamily,
    tls: int,
    mac: str | None,
    scheme: str,
    context: Any,
) -> None:
    # Only a verified context needs the MAC
    device = _patch(mocker, MockTpapDevice(family))
    transport = _transport(family, tpap=_discovered(tls, port=None, pake=[2], mac=mac))

    assert await transport.send(json_dumps(DUMMY_QUERY)) == DEVICE_RESPONSE

    assert {url.scheme for url in device.urls} == {scheme}
    used = device.ssl[0]
    assert device.ssl == [used] * 3
    shared = await get_shared_ssl_context()
    if context is False:
        assert used is False
    elif context == "shared":
        assert used is shared
    else:
        # Its own context, for TP-Link's root CA and the MAC check, with the
        # suites of the shared one
        assert isinstance(used, ssl.SSLContext)
        assert used is not shared
        assert used.verify_mode == ssl.CERT_REQUIRED
        assert not used.check_hostname
        assert used.get_ca_certs()
        assert used.sslobject_class is not ssl.SSLObject
        assert used.get_ciphers() == shared.get_ciphers()


@pytest.mark.parametrize(
    ("cert_mac", "matches"),
    [
        pytest.param(b"AABBCCDDEEFF", True, id="device-mac"),
        pytest.param(b"112233445566", False, id="other-device"),
    ],
)
async def test_tls_2_handshake_requires_the_device_mac(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, cert_mac: bytes, matches: bool
) -> None:
    """A real TLS handshake fails unless the certificate names the device MAC."""
    root_key = ec.generate_private_key(ec.SECP256R1())
    root = build_certificate(root_key, "test root", "test root", root_key, is_ca=True)
    device_key = ec.generate_private_key(ec.SECP256R1())
    device = build_certificate(
        device_key,
        "device",
        "test root",
        root_key,
        subject_alt_names=[mac_name(cert_mac)],
    )
    cert_file, key_file = tmp_path / "device.pem", tmp_path / "device.key"
    cert_file.write_bytes(device.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        device_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert_file, key_file)
    monkeypatch.setattr(
        tpaptransport,
        "_TPAP_ROOT_CA_PEM",
        root.public_bytes(serialization.Encoding.PEM).decode(),
    )
    transport = _transport(
        DeviceFamily.SmartTapoRobovac,
        https=True,
        tpap=_discovered(2, port=4433, mac="AA-BB-CC-DD-EE-FF"),
    )
    client_ctx = await transport._get_ssl_context()
    assert isinstance(client_ctx, ssl.SSLContext)

    if matches:
        _tls_handshake(client_ctx, server_ctx)
    else:
        with pytest.raises(ssl.SSLCertVerificationError, match="device MAC"):
            _tls_handshake(client_ctx, server_ctx)


@pytest.mark.parametrize(
    ("family", "key_type", "accepted"),
    [
        pytest.param(DeviceFamily.SmartTapoPlug, "ec", True, id="plug-ecdsa"),
        pytest.param(DeviceFamily.SmartTapoPlug, "rsa", True, id="plug-rsa"),
        pytest.param(DeviceFamily.SmartTapoRobovac, "rsa", True, id="vacuum-rsa"),
        pytest.param(DeviceFamily.SmartIpCamera, "rsa", True, id="camera-rsa"),
    ],
)
async def test_tls_1_handshake_suites(
    tmp_path: Any, family: DeviceFamily, key_type: str, accepted: bool
) -> None:
    """With tls 1 the shared context takes an ECDSA or an RSA certificate."""
    key = (
        ec.generate_private_key(ec.SECP256R1())
        if key_type == "ec"
        else rsa.generate_private_key(public_exponent=65537, key_size=2048)
    )
    server_ctx = _server_context(tmp_path, key)
    transport = _transport(family, tpap=_discovered(1, port=443))
    client_ctx = await transport._get_ssl_context()
    assert isinstance(client_ctx, ssl.SSLContext)

    if accepted:
        _tls_handshake(client_ctx, server_ctx)
    else:
        with pytest.raises(ssl.SSLError):
            _tls_handshake(client_ctx, server_ctx)


def test_spake2p_matches_the_rfc_9383_test_vectors() -> None:
    """RFC 9383 appendix C, P256-SHA256-HKDF-SHA256-HMAC-SHA256."""
    w0 = int("bb8e1bbcf3c48f62c08db243652ae55d3e5586053fca77102994f23ad95491b3", 16)
    w1 = int("7e945f34d78785b8a3ef44d0df5a1a97d6b3b460409a345ca7830387a74b1dba", 16)
    x = int("d1232c8e8693d02368976c174e2088851b8365d0d79a9eee709c6a05a2fad539", 16)
    dev_share = _hex(
        "04c0f65da0d11927bdf5d560c69e1d7d939a05b0e88291887d679fcadea75810fb"
        "5cc1ca7494db39e82ff2f50665255d76173e09986ab46742c798a9a68437b048"
    )

    user_share, user_confirm, dev_confirm, shared_key = tpaptransport._spake2p_share(
        w0,
        w1,
        x,
        dev_share,
        b"SPAKE2+-P256-SHA256-HKDF-SHA256-HMAC-SHA256 Test Vectors",
        b"client",
        b"server",
    )

    assert user_share == _hex(
        "04ef3bd051bf78a2234ec0df197f7828060fe9856503579bb1733009042c15c0c1"
        "de127727f418b5966afadfdd95a6e4591d171056b333dab97a79c7193e341727"
    )
    assert user_confirm == _hex(
        "926cc713504b9b4d76c9162ded04b5493e89109f6d89462cd33adc46fda27527"
    )
    assert dev_confirm == _hex(
        "9747bcc4f8fe9f63defee53ac9b07876d907d55047e6ff2def2e7529089d3e68"
    )
    assert shared_key == _hex(
        "0c5f8ccd1413423a54f6c1fb26ff01534a87f893779c6e68666d772bfd91f3e7"
    )


def test_spake2p_keys_encode_w0_at_curve_length() -> None:
    """A w0 with a leading zero byte keeps it in the transcript."""
    w0 = 1 << 240
    parts = [b"context", b"", b"", b"user-share", b"dev-share", b"z", b"v"]
    m = tpaptransport._p256_bytes(tpaptransport._p256_point(tpaptransport._SPAKE2P_M))
    n = tpaptransport._p256_bytes(tpaptransport._p256_point(tpaptransport._SPAKE2P_N))
    transcript = b"".join(
        len(part).to_bytes(8, "little") + part
        for part in [*parts[:3], m, n, *parts[3:], w0.to_bytes(32, "big")]
    )
    k_main = hashlib.sha256(transcript).digest()

    context, user_id, dev_id, user_share, dev_share, z, v = parts
    _, _, shared_key = tpaptransport._spake2p_keys(
        context, user_id, dev_id, user_share, dev_share, z, v, w0
    )

    assert shared_key == HKDF(hashes.SHA256(), 32, None, b"SharedKey").derive(k_main)


def _share_at_infinity() -> bytes:
    # w0*N: the client subtracts w0*N from the device's share
    w0, _ = tpaptransport._spake2p_w0_w1(b"secret", b"salt", 100)
    return (w0 * tpaptransport._p256_point(tpaptransport._SPAKE2P_N)).to_bytes(
        "uncompressed"
    )


@pytest.mark.parametrize(
    "share",
    [
        pytest.param(b"\x04" + b"\x01" * 64, id="not-on-the-curve"),
        pytest.param(b"\x05" + b"\x01" * 64, id="unknown-encoding"),
        pytest.param(b"\x01" * 64, id="raw"),
        pytest.param(b"", id="empty"),
        pytest.param(_share_at_infinity(), id="point-at-infinity"),
    ],
)
def test_generate_share_refuses_an_invalid_device_share(share: bytes) -> None:
    with pytest.raises(ValueError, match="Invalid SPAKE2\\+ point"):
        TpapTransport.generate_share(b"secret", b"salt", 100, b"u", b"d", share)


def test_generate_share_takes_a_compressed_device_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The transcript and the confirmation take the share uncompressed."""
    point = 12345 * NIST256p.generator
    values = []
    for encoding in ("uncompressed", "compressed"):
        monkeypatch.setattr(secrets, "randbelow", lambda n: 41)
        values.append(
            TpapTransport.generate_share(
                b"secret", b"salt", 100, b"u", b"d", point.to_bytes(encoding)
            )
        )

    assert values[0] == values[1]


def test_p256_order_is_a_plain_int() -> None:
    """Ecdsa returns an mpz order when gmpy2 is installed."""
    assert type(tpaptransport._P256_ORDER) is int


def test_password_encoding_helpers() -> None:
    masked = tpaptransport._authkey_mask("abc", "xy", "0123456789")
    assert len(masked) == 3
    assert tpaptransport._sha1_username_mac_shadow("", "AABBCCDDEEFF", "p") == "p"
    assert tpaptransport._sha1_username_mac_shadow(
        "user", "AABBCCDDEEFF", "p"
    ) == tpaptransport._sha1_hex(tpaptransport._md5_hex("user") + "_AA:BB:CC:DD:EE:FF")
    assert tpaptransport._md5_crypt("pass", "") is None
    assert tpaptransport._md5_crypt("pass", "$1$salt$") is not None
    assert tpaptransport._md5_crypt("pass", "$1$salt") is not None
    assert tpaptransport._sha256_crypt("pass", "") is None
    assert tpaptransport._sha256_crypt("pass", "$5$rounds=oops$salt") is not None


# The test vectors of https://www.akkadia.org/drepper/SHA-crypt.txt, which
# `openssl passwd -5` also produces.
@pytest.mark.parametrize(
    ("password", "prefix", "expected"),
    [
        pytest.param(
            "Hello world!",
            "$5$saltstring",
            "$5$saltstring$5B8vYYiY.CVt1RlTTf8KbXBH3hsxY/GNooZaBBGWEc5",
            id="default-rounds",
        ),
        pytest.param(
            "Hello world!",
            "$5$rounds=10000$saltstringsaltstring",
            "$5$rounds=10000$saltstringsaltst$3xv.VbSHBb41AL9AvLeujZkZRBAwqFMz2.opqey6IcA",
            id="rounds-in-prefix",
        ),
        pytest.param(
            "This is just a test",
            "$5$rounds=5000$toolongsaltstring",
            "$5$rounds=5000$toolongsaltstrin$Un/5jzAHMgOGZ5.mWJpuVolil07guHPvOW8mGRcvxa5",
            id="explicit-default-rounds-kept",
        ),
        pytest.param(
            "a very much longer text to encrypt.  "
            "This one even stretches over morethan one line.",
            "$5$rounds=1400$anotherlongsaltstring",
            "$5$rounds=1400$anotherlongsalts$Rx.j8H.h8HjEDGomFU8bDkXm3XIUnzyxf12oP84Bnq1",
            id="long-password",
        ),
        pytest.param(
            "we have a short salt string but not a short password",
            "$5$rounds=77777$short",
            "$5$rounds=77777$short$JiO1O3ZpDAxGJeaDIuqCoEFysAe1mZNJRs3pw0KQRd/",
            id="short-salt",
        ),
        pytest.param(
            "the minimum number is still observed",
            "$5$rounds=10$roundstoolow",
            "$5$rounds=1000$roundstoolow$yfvwcWrQ8l/K0DAWyuPMDNHpIVlTQebY9l/gL972bIC",
            id="rounds-below-minimum",
        ),
    ],
)
def test_sha256_crypt_shadow(password: str, prefix: str, expected: str) -> None:
    assert tpaptransport._sha256_crypt(password, prefix) == expected


# Produced by `openssl passwd -1`.
@pytest.mark.parametrize(
    ("password", "prefix", "expected"),
    [
        pytest.param("pass", "$1$saltsalt$", "$1$saltsalt$hZR.9zfJXcVTsa9iTxnQR1"),
        pytest.param("pass", "$1$salt", "$1$salt$M6xQvx9eSlM4zTu69di5B/"),
        pytest.param(
            "correct horse battery staple",
            "$1$longersaltstring$",
            "$1$longersa$COeekwSWUn4OO9X02U7s21",
            id="salt-truncated",
        ),
        pytest.param("", "$1$TFsy6I", "$1$TFsy6I$uDeFAJQ.oIhIuUsAK14Zf1", id="empty"),
    ],
)
def test_md5_crypt_shadow(password: str, prefix: str, expected: str) -> None:
    assert tpaptransport._md5_crypt(password, prefix) == expected


def test_sha256_crypt_of_a_c120() -> None:
    """What a C120 on firmware 1.9.4 asked for, with the `tapo` library's hash."""
    extra_crypt = {
        "type": "password_shadow",
        "params": {
            "passwd_id": 5,
            "passwd_prefix": "$5$SanLv2iJ5eS/8F85$",
            "passwd_rounds": 5000,
            "passwd_salt": "SanLv2iJ5eS/8F85",
        },
    }

    assert (
        TpapTransport.generate_credential(extra_crypt, "", "hunter2", "")
        == "$5$SanLv2iJ5eS/8F85$bpyBLtYAtKvh8tnNopK6r.tH3KYe39JLToe4minczu6"
    )


@pytest.mark.parametrize(
    ("passwd_id", "prefix", "password", "match"),
    [
        # The prefix rounds come from an unauthenticated reply and are hashed
        # on the event loop
        pytest.param(
            5,
            "$5$rounds=100001$salt$",
            "pass",
            "too many passwd_prefix rounds",
            id="too-many-rounds",
        ),
        # A salt outside crypt()'s alphabet or a NUL in the password: the login
        # would fail and count toward the device's lockout
        pytest.param(1, "$1$sa!t$", "pass", "crypt salt", id="md5-salt"),
        pytest.param(5, "$5$sa!t$", "pass", "crypt salt", id="sha256-salt"),
        pytest.param(1, "$1$salt$", "pa\x00ss", "NULL bytes", id="md5-nul"),
        pytest.param(5, "$5$salt$", "pa\x00ss", "NULL bytes", id="sha256-nul"),
    ],
)
def test_crypt_refusals(passwd_id: int, prefix: str, password: str, match: str) -> None:
    extra_crypt = {
        "type": "password_shadow",
        "params": {"passwd_id": passwd_id, "passwd_prefix": prefix},
    }

    with pytest.raises(KasaException, match=match):
        TpapTransport.generate_credential(extra_crypt, "", password, "")


@pytest.mark.parametrize(("passwd_id", "prefix"), [(1, "$1$salt$"), (5, "$5$salt$")])
def test_crypt_of_a_password_longer_than_passlib_hashes(
    passwd_id: int, prefix: str
) -> None:
    """Longer than 4,096 characters, the passcode is used as it is."""
    extra_crypt = {
        "type": "password_shadow",
        "params": {"passwd_id": passwd_id, "passwd_prefix": prefix},
    }
    password = "x" * 5000

    assert TpapTransport.generate_credential(extra_crypt, "", password, "") == password


@pytest.mark.parametrize(
    ("extra_crypt", "username", "passcode", "expected"),
    [
        pytest.param(None, "user", "pass", "user/pass", id="none"),
        pytest.param({}, "", "pass", "pass", id="empty"),
        pytest.param(
            {"type": "password_shadow"}, "", "pass", "pass", id="no-params-no-user"
        ),
        pytest.param(
            {"type": "password_shadow", "params": {"passwd_id": 2}},
            "user",
            "pass",
            tpaptransport._sha1_hex("pass"),
            id="shadow-sha1",
        ),
        pytest.param(
            {"type": "password_shadow", "params": {"passwd_id": 3}},
            "user",
            "pass",
            tpaptransport._sha1_username_mac_shadow("user", "AABBCCDDEEFF", "pass"),
            id="shadow-user-and-mac",
        ),
        pytest.param(
            {
                "type": "password_authkey",
                "params": {
                    "authkey_tmpkey": "xy",
                    "authkey_dictionary": "0123456789",
                },
            },
            "user",
            "pass",
            tpaptransport._authkey_mask("pass", "xy", "0123456789"),
            id="authkey",
        ),
        pytest.param(
            {
                "type": "password_sha_with_salt",
                "params": {
                    "sha_name": 0,
                    "sha_salt": base64.b64encode(b"salt").decode(),
                },
            },
            "user",
            "pass",
            hashlib.sha256(b"adminsaltpass").hexdigest(),
            id="sha-with-salt",
        ),
        pytest.param(
            {"type": "unknown", "params": {}}, "user", "pass", "user/pass", id="unknown"
        ),
        # Only passwd_prefix sets the rounds; passwd_rounds is not used
        pytest.param(
            {
                "type": "password_shadow",
                "params": {
                    "passwd_id": 5,
                    "passwd_prefix": "$5$saltstring",
                    "passwd_rounds": 10000,
                },
            },
            "",
            "Hello world!",
            "$5$saltstring$5B8vYYiY.CVt1RlTTf8KbXBH3hsxY/GNooZaBBGWEc5",
            id="shadow-sha256-ignores-passwd-rounds",
        ),
        pytest.param(
            {
                "type": "password_shadow",
                "params": {"passwd_id": 1, "passwd_prefix": "$1$salt$"},
            },
            "user",
            "pass",
            "$1$salt$M6xQvx9eSlM4zTu69di5B/",
            id="shadow-md5-prefix",
        ),
        pytest.param(
            {
                "type": "password_shadow",
                "params": {"passwd_id": 5, "passwd_prefix": "$5$salt$"},
            },
            "user",
            "pass",
            lambda value: value.startswith("$5$salt$"),
            id="shadow-sha256-prefix",
        ),
        # The fallbacks
        pytest.param(
            {"type": "password_authkey", "params": {}},
            "user",
            "pass",
            "pass",
            id="authkey-missing-params",
        ),
        pytest.param(
            {"type": "password_shadow", "params": {"passwd_id": 99}},
            "user",
            "pass",
            "pass",
            id="shadow-unknown-id",
        ),
        pytest.param(
            {"type": "password_shadow"},
            "user",
            "pass",
            "user/pass",
            id="shadow-without-params",
        ),
        pytest.param(
            {"type": "password_authkey"},
            "user",
            "pass",
            "user/pass",
            id="authkey-without-params",
        ),
        pytest.param(
            {"type": "password_sha_with_salt"},
            "user",
            "pass",
            "user/pass",
            id="sha-with-salt-without-params",
        ),
    ],
)
def test_generate_credential(
    extra_crypt: dict[str, Any] | None,
    username: str,
    passcode: str,
    expected: str | Callable[[str], bool],
) -> None:
    value = TpapTransport.generate_credential(
        extra_crypt, username, passcode, "AABBCCDDEEFF"
    )

    assert expected(value) if callable(expected) else value == expected


SHADOW = "password_shadow"
SHA_SALT = "password_sha_with_salt"


@pytest.mark.parametrize(
    ("extra_crypt", "match"),
    [
        pytest.param(
            {"type": SHADOW, "params": "not-a-dict"}, "invalid params", id="params-text"
        ),
        pytest.param(
            {"type": SHADOW, "params": {"passwd_id": "bad"}},
            "invalid passwd_id",
            id="passwd-id-text",
        ),
        pytest.param(
            {"type": SHADOW, "params": {"passwd_id": True}},
            "invalid passwd_id",
            id="passwd-id-true",
        ),
        pytest.param(
            {"type": SHADOW, "params": {"passwd_id": 3.5}},
            "invalid passwd_id",
            id="passwd-id-fraction",
        ),
        pytest.param(
            {"type": SHA_SALT, "params": {"sha_name": "bad", "sha_salt": "c2FsdA=="}},
            "invalid sha_name",
            id="sha-name",
        ),
        pytest.param(
            {"type": SHA_SALT, "params": {"sha_name": 0, "sha_salt": "not base64!"}},
            "invalid sha_salt",
            id="sha-salt",
        ),
    ],
)
def test_generate_credential_refuses_unreadable_params(
    extra_crypt: dict[str, Any], match: str
) -> None:
    with pytest.raises(KasaException, match=match):
        TpapTransport.generate_credential(extra_crypt, "user", "pass", "AABBCCDDEEFF")


@pytest.mark.parametrize(
    ("sha_salt", "error"),
    [
        pytest.param("YWJj!", KasaException, id="not-base64"),
        pytest.param("YW-Jj", KasaException, id="url-safe"),
        pytest.param(" YW\tJj\r\n", None, id="ascii-whitespace"),
    ],
)
async def test_sha_salt_is_read_as_the_app_does(
    mocker: MockerFixture, sha_salt: str, error: type[Exception] | None
) -> None:
    extra_crypt = {"type": SHA_SALT, "params": {"sha_name": 0, "sha_salt": sha_salt}}
    # The salt is "abc" when the base64 is read as the app reads it
    userpw = hashlib.sha256(f"adminabc{MOCK_PWD}".encode()).hexdigest()
    device = _patch(
        mocker, MockTpapDevice(extra_crypt=extra_crypt, passcodes={"userpw": userpw})
    )
    transport = _transport(device=device)

    with pytest.raises(error, match="invalid sha_salt") if error else nullcontext():
        await transport.perform_handshake()

    assert device.calls == Counter(pake_register=1, pake_share=int(error is None))
    assert device.failed_attempts == 0


def test_load_certificate() -> None:
    cert_key = ec.generate_private_key(ec.SECP256R1())
    leaf_cert = build_certificate(cert_key, "leaf", "leaf", cert_key)
    pem = leaf_cert.public_bytes(serialization.Encoding.PEM).decode()
    der_b64 = base64.b64encode(
        leaf_cert.public_bytes(serialization.Encoding.DER)
    ).decode()

    assert tpaptransport._load_certificate(pem).subject == leaf_cert.subject
    assert tpaptransport._load_certificate(der_b64).subject == leaf_cert.subject

    with pytest.raises(KasaException, match="empty certificate value"):
        tpaptransport._load_certificate("   ")
    with pytest.raises(KasaException, match="invalid certificate value"):
        tpaptransport._load_certificate("totally-invalid")


YESTERDAY = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=12)


@pytest.mark.parametrize(
    ("root_kwargs", "ica_kwargs", "dac_kwargs", "dac_issuer", "send_ica", "valid"),
    [
        # The chain is checked as path validation does, not only its signatures
        pytest.param({}, {}, {}, "ica", True, True, id="valid"),
        pytest.param(
            {},
            {"extensions": [(_usage(cert_sign=True), True)]},
            {},
            "ica",
            True,
            True,
            id="valid-with-key-usage",
        ),
        pytest.param(
            {},
            {},
            {"extensions": [(UNKNOWN_EXTENSION, False)]},
            "ica",
            True,
            True,
            id="unknown-not-critical",
        ),
        pytest.param({}, {"is_ca": False}, {}, "ica", True, False, id="ica-not-a-ca"),
        pytest.param(
            {},
            {"basic_constraints": False},
            {},
            "ica",
            True,
            False,
            id="ica-without-basic-constraints",
        ),
        pytest.param(
            {},
            {"extensions": [(_usage(cert_sign=False), True)]},
            {},
            "ica",
            True,
            False,
            id="ica-may-not-sign",
        ),
        pytest.param({}, {}, {}, "someone else", True, False, id="issuer-name"),
        pytest.param(
            {},
            {"extensions": [(UNKNOWN_EXTENSION, True)]},
            {},
            "ica",
            True,
            False,
            id="ica-unknown-critical",
        ),
        pytest.param(
            {},
            {},
            {"extensions": [(UNKNOWN_EXTENSION, True)]},
            "ica",
            True,
            False,
            id="dac-unknown-critical",
        ),
        # The root and the intermediate may sign with ECDSA or RSA
        pytest.param(
            {"key": "rsa"}, {"key": "rsa"}, {}, "ica", True, True, id="rsa-signers"
        ),
        # A valid RSA-PSS signature from an RSA intermediate passes, as in PKIX
        pytest.param(
            {},
            {"key": "rsa"},
            {
                "rsa_padding": padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()), salt_length=32
                )
            },
            "ica",
            True,
            True,
            id="rsa-pss",
        ),
        # The app validates the chain the device sends, intermediate included
        pytest.param({}, {}, {}, "root", False, True, id="issued-by-the-root"),
        pytest.param({}, {}, {}, "root", True, False, id="ica-did-not-issue-it"),
        # The root's own validity and path length count, as in PKIX over the
        # path the app builds
        pytest.param(
            {"not_valid_after": YESTERDAY},
            {},
            {},
            "root",
            False,
            False,
            id="expired-root",
        ),
        pytest.param(
            {"path_length": 0}, {}, {}, "root", False, True, id="root-path-length"
        ),
        pytest.param(
            {"path_length": 0},
            {},
            {},
            "ica",
            True,
            False,
            id="root-path-length-exceeded",
        ),
        pytest.param(
            {},
            {"not_valid_after": YESTERDAY},
            {},
            "ica",
            True,
            False,
            id="expired-ica",
        ),
        pytest.param(
            {},
            {},
            {"not_valid_after": YESTERDAY},
            "ica",
            True,
            False,
            id="expired-dac",
        ),
        pytest.param({"unloadable": True}, {}, {}, "root", False, False, id="no-root"),
    ],
)
def test_verify_dac_chain(
    monkeypatch: pytest.MonkeyPatch,
    root_kwargs: dict[str, Any],
    ica_kwargs: dict[str, Any],
    dac_kwargs: dict[str, Any],
    dac_issuer: str,
    send_ica: bool,
    valid: bool,
) -> None:
    root_kwargs, ica_kwargs = dict(root_kwargs), dict(ica_kwargs)
    unloadable = root_kwargs.pop("unloadable", False)
    root_key = _key(root_kwargs.pop("key", "ec"))
    ica_key = _key(ica_kwargs.pop("key", "ec"))
    dac_key = ec.generate_private_key(ec.SECP256R1())
    root = build_certificate(
        root_key, "root", "root", root_key, **{"is_ca": True, **root_kwargs}
    )
    ica = build_certificate(
        ica_key, "ica", "root", root_key, **{"is_ca": True, **ica_kwargs}
    )
    issuer_key = root_key if dac_issuer == "root" else ica_key
    dac = build_certificate(dac_key, "dac", dac_issuer, issuer_key, **dac_kwargs)
    if "rsa_padding" in dac_kwargs:
        assert dac.signature_algorithm_oid == SignatureAlgorithmOID.RSASSA_PSS
    if unloadable:
        monkeypatch.setattr(
            tpaptransport,
            "_load_root_ca_certificate",
            lambda: (_ for _ in ()).throw(ValueError("boom")),
        )
    else:
        monkeypatch.setattr(tpaptransport, "_load_root_ca_certificate", lambda: root)

    if valid:
        tpaptransport._verify_dac_chain(dac, ica if send_ica else None)
        return
    # The library's path validation names its own reasons
    with pytest.raises(KasaException, match="certificate chain verification failed"):
        tpaptransport._verify_dac_chain(dac, ica if send_ica else None)


def test_verify_dac_needs_an_ec_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The proof is an ECDSA signature, so a DAC with another key type fails."""
    root_key = ec.generate_private_key(ec.SECP256R1())
    root = build_certificate(root_key, "root", "root", root_key, is_ca=True)
    dac_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    dac = build_certificate(dac_key, "dac", "root", root_key)
    monkeypatch.setattr(
        tpaptransport,
        "_TPAP_ROOT_CA_PEM",
        root.public_bytes(serialization.Encoding.PEM).decode(),
    )
    dac_der = base64.b64encode(dac.public_bytes(serialization.Encoding.DER)).decode()

    with pytest.raises(KasaException, match="unsupported proof public key type"):
        tpaptransport._verify_dac(
            dac_der, "", base64.b64encode(b"proof").decode(), b"m"
        )


@pytest.mark.parametrize(
    ("der", "mac", "expected"),
    [
        pytest.param(
            _device_cert_der([mac_name(b"AABBCCDDEEFF")]),
            "AA-BB-CC-DD-EE-FF",
            True,
            id="udp",
        ),
        pytest.param(
            _device_cert_der([mac_name(b"AABBCCDDEEFF")]),
            "aa:bb:cc:dd:ee:ff",
            True,
            id="lc",
        ),
        pytest.param(
            _device_cert_der([mac_name(b"mac=AA:BB:CC:DD:EE:FF")]),
            "AABBCCDDEEFF",
            True,
            id="in-text",
        ),
        pytest.param(
            _device_cert_der([mac_name(b"x" * 200 + b"AABBCCDDEEFF")]),
            "AABBCCDDEEFF",
            True,
            id="long-form-length",
        ),
        pytest.param(
            _device_cert_der([mac_name(b"112233445566")]),
            "AABBCCDDEEFF",
            False,
            id="other",
        ),
        pytest.param(
            _device_cert_der([mac_name(b"AABBCCDDEEFF", oid="1.2.3.4")]),
            "AABBCCDDEEFF",
            False,
            id="other-oid",
        ),
        pytest.param(
            _device_cert_der([x509.DNSName("AABBCCDDEEFF")]),
            "AABBCCDDEEFF",
            False,
            id="dns-name",
        ),
        pytest.param(_device_cert_der(None), "AABBCCDDEEFF", False, id="no-san"),
        pytest.param(None, "AABBCCDDEEFF", False, id="no-certificate"),
        pytest.param(
            b"not a certificate", "AABBCCDDEEFF", False, id="not-a-certificate"
        ),
    ],
)
def test_certificate_names_mac(der: bytes | None, mac: str, expected: bool) -> None:
    assert tpaptransport._certificate_names_mac(der, mac) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(b"", "", id="empty"),
        pytest.param(b"\x04", "", id="no-length"),
        pytest.param(b"\x04\x03abc", "abc", id="short-form"),
        pytest.param(b"\x04\x81\x80" + b"a" * 128, "a" * 128, id="long-form"),
        pytest.param(b"\x04\x81\x03abc", "", id="long-form-not-minimal"),
    ],
)
def test_der_string(value: bytes, expected: str) -> None:
    assert tpaptransport._der_string(value) == expected


class DacChain:
    """A device attestation certificate, its optional intermediate and root."""

    def __init__(self, *, with_ica: bool = False) -> None:
        root_key = ec.generate_private_key(ec.SECP256R1())
        self.root = build_certificate(root_key, "root", "root", root_key, is_ca=True)
        issuer_key, issuer_name = root_key, "root"
        self.ica = None
        if with_ica:
            ica_key = ec.generate_private_key(ec.SECP256R1())
            self.ica = build_certificate(ica_key, "ica", "root", root_key, is_ca=True)
            issuer_key, issuer_name = ica_key, "ica"
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.dac = build_certificate(self.key, "dac", issuer_name, issuer_key)

    def attest(self, message: bytes) -> dict[str, str]:
        der = serialization.Encoding.DER
        return {
            "dac_ca": _b64(self.dac.public_bytes(der)),
            "dac_ica": _b64(self.ica.public_bytes(der)) if self.ica else "",
            "dac_proof": _b64(self.key.sign(message, ec.ECDSA(hashes.SHA256()))),
        }


class MockTpapDevice:
    """A TPAP device with metadata discovery, device-side SPAKE2+, and /ds.

    The device holds one encoded passcode for each passcode type, as a device
    holds its registration records, and refuses a login that does not prove it.
    """

    class _mock_response:
        def __init__(self, status: int, body: Any) -> None:
            self.status = status
            self._body = body

        async def __aenter__(self) -> MockTpapDevice._mock_response:
            return self

        async def __aexit__(self, exc_t: Any, exc_v: Any, exc_tb: Any) -> None:
            pass

        async def read(self) -> bytes:
            if isinstance(self._body, bytes):
                return self._body
            return json_dumps(self._body).encode()

    def __init__(
        self,
        family: DeviceFamily = DeviceFamily.SmartTapoPlug,
        *,
        tls: int | None = 0,
        port: int | None = 80,
        pake: Sequence[int] | None = (2,),
        dac: bool = False,
        mac: str = MOCK_MAC,
        password: str = MOCK_PWD,
        passcodes: dict[str, str] | None = None,
        extra_crypt: Any = ABSENT,
        suite: int = 1,
        cipher: str = "aes_128_ccm",
        start_seq: int = 1,
        dac_chain: DacChain | None = None,
        replies: dict[str, Any] | None = None,
        register: dict[str, Any] | None = None,
        share: dict[str, Any] | None = None,
        ds_replies: list[tuple[int, Any]] | None = None,
        response: Any = None,
        camera: bool | None = None,
        backend: Any = None,
        share_at_infinity: bool = False,
    ) -> None:
        camera = family in CAMERAS if camera is None else camera
        if extra_crypt is ABSENT:
            extra_crypt = None if camera else PASSWORD_SHADOW
        self.extra_crypt = extra_crypt
        hashed = (
            tpaptransport._md5_hex(password)
            if camera
            else tpaptransport._sha1_hex(password)
        )
        self.passcodes = passcodes or {"userpw": hashed, "shared_token": hashed}
        # Only a device that attests itself holds the default passcode as it is
        self.attested = not camera and tls == 0 and dac and 0 in (pake or ())
        self.tpap = {
            "tls": tls,
            "port": port,
            "pake": None if pake is None else list(pake),
            "dac": int(dac),
        }
        self.mac = mac
        self.suite = suite
        self.cipher = cipher
        self.start_seq = start_seq
        self.dac_chain = dac_chain
        self.replies = replies or {}
        self.register = register or {}
        self.share = share or {}
        self.ds_replies = list(ds_replies or [])
        self.response = DEVICE_RESPONSE if response is None else response
        #: A fake SMART device that answers the /ds requests instead
        self.backend = backend
        self.share_at_infinity = share_at_infinity
        self.failed_attempts = 0
        self.calls: Counter[str] = Counter()
        self.params: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        self.urls: list[URL] = []
        self.ssl: list[Any] = []

    async def post(
        self,
        url: URL,
        *,
        json: dict[str, Any] | None = None,
        data: bytes | None = None,
        ssl: Any = None,
        **_: Any,
    ) -> MockTpapDevice._mock_response:
        await asyncio.sleep(0)  # let other requests run, as on a network
        self.urls.append(url)
        self.ssl.append(ssl)
        if json is None:
            assert data is not None
            self.calls["request"] += 1
            if self.ds_replies:
                return self._mock_response(*self.ds_replies.pop(0))
            return self._mock_response(200, await self._request(url, data))

        step = json["params"]["sub_method"]
        self.calls[step] += 1
        self.params[step].append(json["params"])
        reply = self.replies.get(step)
        if isinstance(reply, list):
            # One reply per call, then the device answers normally
            reply = reply.pop(0) if reply else None
        if reply is not None:
            if isinstance(reply, tuple):
                return self._mock_response(*reply)
            return self._mock_response(200, reply)
        handler = {
            "discover": self._discover,
            "pake_register": self._pake_register,
            "pake_share": self._pake_share,
        }[step]
        return self._mock_response(200, handler(json["params"]))

    @staticmethod
    def _apply(result: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
        for key, value in changes.items():
            if value is ABSENT:
                result.pop(key, None)
            elif callable(value):
                result[key] = value(result[key])
            else:
                result[key] = value
        return result

    def _discover(self, params: dict[str, Any]) -> dict[str, Any]:
        tpap = {key: value for key, value in self.tpap.items() if value is not None}
        return {"error_code": 0, "result": {"mac": self.mac, "tpap": tpap}}

    def _pake_register(self, params: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {
            "cipher_suites": self.suite,
            "iterations": 100,
            "encryption": self.cipher,
        }
        if self.extra_crypt is not None:
            result["extra_crypt"] = self.extra_crypt
        iterations = self.register.get("iterations", 100)
        if not isinstance(iterations, int) or not 0 < iterations <= 100_000:
            iterations = 10_000

        passcode = self.passcodes.get(params["passcode_type"])
        if passcode is None and params["passcode_type"] == "default_userpw":
            passcode = TpapTransport.generate_default_passcode(self.mac)
            if not self.attested:
                passcode = TpapTransport.generate_credential(
                    self.extra_crypt, "", passcode, self.mac.replace(":", "")
                )
        salt = secrets.token_bytes(16)
        # The device side of SPAKE2+: dev_share = y*G + w0*N
        self._w0, self._w1 = tpaptransport._spake2p_w0_w1(
            (passcode or "").encode(), salt, iterations
        )
        self._y = secrets.randbelow(tpaptransport._P256_ORDER - 1) + 1
        self._dev_share = tpaptransport._p256_bytes(
            self._y * NIST256p.generator
            + self._w0 * tpaptransport._p256_point(tpaptransport._SPAKE2P_N)
        )
        if self.share_at_infinity:
            # w0*N: the client subtracts w0*N from the device's share, which
            # leaves the point at infinity
            self._dev_share = tpaptransport._p256_bytes(
                self._w0 * tpaptransport._p256_point(tpaptransport._SPAKE2P_N)
            )
        self._user_random = base64.b64decode(params["user_random"])
        self._dev_random = secrets.token_bytes(32)
        result["dev_random"] = _b64(self._dev_random)
        result["dev_salt"] = _b64(salt)
        result["dev_share"] = _b64(self._dev_share)
        return {"error_code": 0, "result": self._apply(result, self.register)}

    def _pake_share(self, params: dict[str, Any]) -> dict[str, Any]:
        user_share = base64.b64decode(params["user_share"])
        # Z = y*(X - w0*M) and V = y*L, with L = w1*G
        t = tpaptransport._p256_point(user_share) + (
            -(self._w0 * tpaptransport._p256_point(tpaptransport._SPAKE2P_M))
        )
        z = tpaptransport._p256_bytes(self._y * t)
        v = tpaptransport._p256_bytes(self._y * (self._w1 * NIST256p.generator))
        context = hashlib.sha256(
            b"PAKE V1" + self._user_random + self._dev_random
        ).digest()
        user_confirm_key, dev_confirm_key, shared_key = tpaptransport._spake2p_keys(
            context, b"", b"", user_share, self._dev_share, z, v, self._w0
        )
        expected = hmac.new(user_confirm_key, self._dev_share, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, base64.b64decode(params["user_confirm"])):
            self.failed_attempts += 1
            return {
                "error_code": SmartErrorCode.STAT_ACCESS_ERROR.value,
                "error_info": {
                    "lockedMinute": 0,
                    "failedAttempts": self.failed_attempts,
                    "remainAttempts": 15 - self.failed_attempts,
                },
            }

        dev_confirm = hmac.new(dev_confirm_key, user_share, hashlib.sha256).digest()
        result: dict[str, Any] = {
            "dev_confirm": _b64(dev_confirm),
            "stok": MOCK_STOK,
            "start_seq": self.start_seq,
        }
        if "dac_nonce" in params and self.dac_chain:
            nonce = base64.b64decode(params["dac_nonce"])
            result.update(self.dac_chain.attest(shared_key + nonce))
        key, self._base_nonce = TpapEncryptionSession.key_nonce_from_shared(shared_key)
        self._aead = AESCCM(key, tag_length=16)
        return {"error_code": 0, "result": self._apply(result, self.share)}

    async def _request(self, url: URL, data: bytes) -> bytes:
        assert url.path == f"/stok={MOCK_STOK}/ds"
        nonce = self._base_nonce[:-4] + data[:4]
        self.last_request = json_loads(self._aead.decrypt(nonce, data[4:], None))
        body = self.response
        if self.backend is not None:
            body = await self.backend.send(json_dumps(self.last_request))
        plaintext = body if isinstance(body, bytes) else json_dumps(body).encode()
        return data[:4] + self._aead.encrypt(nonce, plaintext, None)
