"""Implementation of the TP-Link TPAP transport.

TPAP is the login newer Tapo and Kasa firmware uses instead of KLAP or AES:
a SPAKE2+ exchange that gives a shared key, then an encrypted session.

The login values are the TLS mode (0 for http, 1 for TLS, 2 for TLS checked
against TP-Link's device root CA), the port, the passcode types the device
accepts (``pake``), whether it proves itself with its attestation certificate
(``dac``) and its MAC. Supply them from UDP discovery, from a saved config,
or explicitly in the connection configuration. A selected non-camera TPAP
endpoint can also provide them in a separate HTTP request before login.
Discovery also gives the md5 of the owning account's user name, and the
account is only tried on a device it owns.

The login rules differ by device kind, as they do in the Tapo and Kasa apps:
:class:`TpapTransport` for Tapo devices and the Kasa devices on the SMART
protocol, :class:`TpapKasaTransport` for Kasa devices on the IOT protocol,
:class:`TpapVacuumTransport` for vacuums and :class:`TpapCameraTransport` for
cameras, doorbells and camera hubs.

pake_register: the client sends a random value, the passcode type, and the
only cipher suite (1, SPAKE2+ on P-256 with SHA-256) and session cipher
(AES-128-CCM) it accepts. The device answers with its own random value, a
salt, an iteration count, its SPAKE2+ share and, in ``extra_crypt``, how the
password has to be encoded.

pake_share: both sides derive w0 and w1 from the encoded password with
PBKDF2-HMAC-SHA256. The client sends its share and confirmation, and the
device answers with its own confirmation, which the client checks, a session
id (``stok``) and a start sequence number. With ``dac`` the device also signs
the shared key and a nonce from the client with its attestation certificate.
A rejected pake_share counts toward the device's lockout, so it is never
retried.

encryption: the session key and nonce come from the shared key with
HKDF-SHA256. Requests go to ``/stok=<stok>/ds``, encrypted with AES-128-CCM
and prefixed with their sequence number, which also goes into the nonce and
increments with every request.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import secrets
import ssl
from dataclasses import replace
from datetime import datetime
from string import hexdigits
from typing import TYPE_CHECKING, Any, ClassVar

from cryptography import x509
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESCCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.x509.verification import (
    Criticality,
    ExtensionPolicy,
    PolicyBuilder,
    Store,
)
from ecdsa import NIST256p, VerifyingKey, der
from ecdsa.ellipticcurve import INFINITY
from ecdsa.errors import MalformedPointError
from passlib.exc import PasswordSizeError
from passlib.hash import md5_crypt, sha256_crypt
from yarl import URL

from kasa.credentials import Credentials
from kasa.deviceconfig import DeviceConfig, TpapParameters, _as_int
from kasa.exceptions import (
    SMART_AUTHENTICATION_ERRORS,
    SMART_RETRYABLE_ERRORS,
    AuthenticationError,
    DeviceError,
    KasaException,
    SmartErrorCode,
    TimeoutError,
    _ConnectionError,
    _RetryableError,
)
from kasa.httpclient import HttpClient
from kasa.json import dumps as json_dumps
from kasa.json import loads as json_loads
from kasa.protocols.protocol import md5

from .basetransport import BaseTransport
from .sslcontext import create_ssl_context, get_ssl_context

_LOGGER = logging.getLogger(__name__)

_PAKE_CONTEXT_TAG = b"PAKE V1"
# The rounds in passwd_prefix come from the unauthenticated pake_register
# reply and are hashed on the event loop; crypt() itself allows up to
# 999,999,999.
_MAX_PASSWD_ROUNDS = 100_000

# With verified TLS the device certificate names the device MAC in a
# SubjectAltName otherName with this OID.
_TLS2_MAC_OID = x509.ObjectIdentifier("1.0.15961.13.375")

_TPAP_ROOT_CA_PEM = """
-----BEGIN CERTIFICATE-----
MIICNzCCAdygAwIBAgIUNLD7w5j5WU/efCe8bqkfGSRGgLYwCgYIKoZIzj0EAwIw
ezEnMCUGA1UEAwweVFAtTElOSyBTWVNURU1TIERFVklDRSBST09UIENBMR0wGwYD
VQQKDBRUUC1MSU5LIFNZU1RFTVMgSU5DLjEPMA0GA1UEBwwGSXJ2aW5lMRMwEQYD
VQQIDApDYWxpZm9ybmlhMQswCQYDVQQGEwJVUzAgFw0yNDExMjIwMjU3NDhaGA8y
MDU0MTExNTAyNTc0OFowezEnMCUGA1UEAwweVFAtTElOSyBTWVNURU1TIERFVklD
RSBST09UIENBMR0wGwYDVQQKDBRUUC1MSU5LIFNZU1RFTVMgSU5DLjEPMA0GA1UE
BwwGSXJ2aW5lMRMwEQYDVQQIDApDYWxpZm9ybmlhMQswCQYDVQQGEwJVUzBZMBMG
ByqGSM49AgEGCCqGSM49AwEHA0IABLwo8H9H6BoJDvcoewi4wPrPryVXir4z4yXV
n29R5XCAcFfKk06pYPupG6pjaKOLKWXnaOdPZThDFxwGLo3urV2jPDA6MAsGA1Ud
DwQEAwIBhjAMBgNVHRMEBTADAQH/MB0GA1UdDgQWBBRivfUtiHYsZBOKo80uZEwk
XhBkdDAKBggqhkjOPQQDAgNJADBGAiEA+7j5jemtXcGYN0unH+9rjVhVAL7WrsOi
5rbc0IIvD6MCIQCZuGGssu4Ygt2V8Vr0QF2fO9wxfNB3aRRMYQ+6lMrLGA==
-----END CERTIFICATE-----
""".strip()


def _md5_hex(value: str) -> str:
    return md5(value.encode()).hex()


def _sha1_hex(value: str) -> str:
    return hashlib.sha1(value.encode()).hexdigest()  # noqa: S324


def _sha256_hex_upper(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest().upper()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _b64decode(value: str) -> bytes:
    """Decode base64 as the app's decoder does.

    ASCII whitespace is skipped, any other character outside the alphabet
    is refused.
    """
    return base64.b64decode(
        value.translate(dict.fromkeys(map(ord, " \t\r\n"))), validate=True
    )


def _normalize_mac(mac: str) -> str:
    """Return the MAC as hex digits without separators, in upper case."""
    return mac.replace(":", "").replace("-", "").upper()


def _authkey_mask(passcode: str, tmpkey: str, dictionary: str) -> str:
    masked = []
    max_length = max(len(tmpkey), len(passcode))
    for index in range(max_length):
        lhs = ord(passcode[index]) if index < len(passcode) else 0xBB
        rhs = ord(tmpkey[index]) if index < len(tmpkey) else 0xBB
        masked.append(dictionary[(lhs ^ rhs) % len(dictionary)])
    return "".join(masked)


def _sha1_username_mac_shadow(username: str, mac12hex: str, password: str) -> str:
    if (
        not username
        or len(mac12hex) != 12
        or not all(char in hexdigits for char in mac12hex)
    ):
        return password

    mac = ":".join(mac12hex[index : index + 2] for index in range(0, 12, 2)).upper()
    return _sha1_hex(_md5_hex(username) + "_" + mac)


def _unsupported_encoding(exc: ValueError) -> KasaException:
    """Return the error for a crypt() passlib refuses.

    A salt outside crypt()'s alphabet or a NUL in the password: the login
    would fail and count toward the device's lockout, so it stops before.
    """
    return KasaException(str(exc))


def _md5_crypt(password: str, prefix: str) -> str | None:
    """Return glibc's crypt() of the password for a ``$1$`` (MD5) prefix."""
    if not prefix or not prefix.startswith("$1$"):
        return None
    salt = prefix[3:].split("$", 1)[0][:8]
    try:
        return md5_crypt.using(salt=salt).hash(password)
    except PasswordSizeError:
        # Longer than passlib hashes: the passcode as it is
        return None
    except ValueError as exc:
        raise _unsupported_encoding(exc) from exc


def _sha256_crypt(password: str, prefix: str) -> str | None:
    """Return glibc's crypt() of the password for a ``$5$`` (SHA-256) prefix.

    Without a round count it uses 5000 rounds and leaves them out of the
    result, see https://www.akkadia.org/drepper/SHA-crypt.txt. Only the
    prefix sets the rounds; ``passwd_rounds`` is not used.
    """
    if not prefix:
        return None

    spec = prefix[3:] if prefix.startswith("$5$") else prefix
    rounds: int | None = None
    if spec.startswith("rounds="):
        rounds_part, _, spec = spec.partition("$")
        try:
            rounds = int(rounds_part.split("=", 1)[1])
        except ValueError:
            rounds = 5000
    salt = spec.split("$", 1)[0][:16]

    if rounds is not None and rounds > _MAX_PASSWD_ROUNDS:
        raise KasaException(f"too many passwd_prefix rounds: {rounds}")
    if rounds is not None:
        rounds = max(1000, rounds)
    try:
        hashed = sha256_crypt.using(salt=salt, rounds=rounds or 5000).hash(password)
    except PasswordSizeError:
        # Longer than passlib hashes: the passcode as it is
        return None
    except ValueError as exc:
        raise _unsupported_encoding(exc) from exc
    if rounds is not None and not hashed.startswith("$5$rounds="):
        # passlib leaves out the default 5000, crypt() keeps a round count
        # the prefix names
        hashed = f"$5$rounds={rounds}${hashed[3:]}"
    return hashed


# SPAKE2+ (RFC 9383) with P-256, SHA-256, HKDF-SHA256 and HMAC-SHA256: TPAP's
# cipher suite 1, the only one the apps offer. The order is an mpz when gmpy2
# is installed; keep the protocol integers plain int.
_P256_ORDER = int(NIST256p.generator.order())
# RFC 9383 section 4: the M and N points for P-256
_SPAKE2P_M = bytes.fromhex(
    "02886e2f97ace46e55ba9dd7242579f2993b64e16ef3dcab95afd497333d8fa12f"
)
_SPAKE2P_N = bytes.fromhex(
    "03d8bbd6c639c62937b04d997f38c3770719c629d7014d49a24b4f98baa1292b49"
)


def _p256_point(data: bytes) -> Any:
    """Return the P-256 point of a SEC1 encoding; an invalid one raises ValueError.

    The point has to lie on the curve, which ecdsa checks for a public key
    but not when it only decodes a point.
    """
    try:
        key = VerifyingKey.from_string(
            data, curve=NIST256p, valid_encodings=("uncompressed", "compressed")
        )
    except MalformedPointError as exc:
        raise ValueError("Invalid SPAKE2+ point") from exc
    return key.pubkey.point


def _p256_bytes(point: Any) -> bytes:
    """Return the uncompressed SEC1 encoding; infinity raises ValueError."""
    if point == INFINITY:
        raise ValueError("Invalid SPAKE2+ point: the point at infinity")
    return point.to_bytes("uncompressed")


# The M and N points, decoded once
_SPAKE2P_M_POINT = _p256_point(_SPAKE2P_M)
_SPAKE2P_N_POINT = _p256_point(_SPAKE2P_N)


def _hkdf(data: bytes, length: int, info: bytes, salt: bytes | None = None) -> bytes:
    """Return HKDF-SHA256 of the data."""
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(
        data
    )


def _spake2p_w0_w1(credential: bytes, salt: bytes, iterations: int) -> tuple[int, int]:
    """Return w0 and w1, from PBKDF2-HMAC-SHA256 of the encoded password."""
    derived = hashlib.pbkdf2_hmac("sha256", credential, salt, iterations, 80)
    return (
        int.from_bytes(derived[:40], "big") % _P256_ORDER,
        int.from_bytes(derived[40:], "big") % _P256_ORDER,
    )


def _spake2p_keys(
    context: bytes,
    user_id: bytes,
    dev_id: bytes,
    user_share: bytes,
    dev_share: bytes,
    z: bytes,
    v: bytes,
    w0: int,
) -> tuple[bytes, bytes, bytes]:
    """Return the confirmation keys of the client and the device, and the shared key.

    They come from the transcript of the exchange; TPAP leaves both
    identities empty.
    """
    parts = (
        context,
        user_id,
        dev_id,
        _p256_bytes(_SPAKE2P_M_POINT),
        _p256_bytes(_SPAKE2P_N_POINT),
        user_share,
        dev_share,
        z,
        v,
        # w0 at the byte length of the curve order, leading zeros kept
        w0.to_bytes((_P256_ORDER.bit_length() + 7) // 8, "big"),
    )
    transcript = b"".join(len(part).to_bytes(8, "little") + part for part in parts)
    k_main = hashlib.sha256(transcript).digest()
    confirmation_keys = _hkdf(k_main, 64, b"ConfirmationKeys")
    shared_key = _hkdf(k_main, 32, b"SharedKey")
    return confirmation_keys[:32], confirmation_keys[32:], shared_key


def _spake2p_share(
    w0: int,
    w1: int,
    x: int,
    dev_share: bytes,
    context: bytes,
    user_id: bytes = b"",
    dev_id: bytes = b"",
) -> tuple[bytes, bytes, bytes, bytes]:
    """Return the client's share and confirmation, the device's, and the shared key."""
    dev_point = _p256_point(dev_share)
    # The transcript and the confirmation take the device share uncompressed,
    # also when the device sent it compressed
    dev_share = _p256_bytes(dev_point)
    user_share = _p256_bytes(x * NIST256p.generator + w0 * _SPAKE2P_M_POINT)
    t = dev_point + (-(w0 * _SPAKE2P_N_POINT))
    user_confirm_key, dev_confirm_key, shared_key = _spake2p_keys(
        context,
        user_id,
        dev_id,
        user_share,
        dev_share,
        _p256_bytes(x * t),
        _p256_bytes(w1 * t),
        w0,
    )
    return (
        user_share,
        hmac.new(user_confirm_key, dev_share, hashlib.sha256).digest(),
        hmac.new(dev_confirm_key, user_share, hashlib.sha256).digest(),
        shared_key,
    )


def _der_string(value: bytes) -> str:
    """Return the text of a DER-encoded string value, such as an OCTET STRING."""
    try:
        length, length_size = der.read_length(value[1:])
    except der.UnexpectedDER:
        return ""
    offset = 1 + length_size
    return value[offset : offset + length].decode("utf-8", "replace")


def _certificate_names_mac(der: bytes | None, mac: str) -> bool:
    """Return True if the certificate's SubjectAltName names the device MAC."""
    if not der:
        return False
    try:
        cert = x509.load_der_x509_certificate(der)
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except (ValueError, x509.ExtensionNotFound):
        return False
    wanted = _normalize_mac(mac)
    return any(
        wanted in _normalize_mac(_der_string(name.value))
        for name in names.value.get_values_for_type(x509.OtherName)
        if name.type_id == _TLS2_MAC_OID
    )


def _mac_checking_sslobject(mac: str) -> type[ssl.SSLObject]:
    """Return an SSLObject class that checks the certificate names the MAC.

    The check runs at the end of every TLS handshake, so it applies to the
    connection the requests then use.
    """

    class _MacCheckingSSLObject(ssl.SSLObject):
        def do_handshake(self) -> None:
            super().do_handshake()
            if not _certificate_names_mac(self.getpeercert(binary_form=True), mac):
                raise ssl.SSLCertVerificationError(
                    "TPAP TLS certificate does not name the device MAC"
                )

    return _MacCheckingSSLObject


def _load_certificate(certificate_value: str) -> x509.Certificate:
    """Load a certificate the device sent, as PEM or DER, base64 or not."""
    raw_value = certificate_value.strip()
    if not raw_value:
        raise KasaException("empty certificate value")

    try:
        data = base64.b64decode(raw_value, validate=True)
    except ValueError:
        data = raw_value.encode()
    try:
        if b"-----BEGIN CERTIFICATE-----" in data:
            return x509.load_pem_x509_certificate(data)
        return x509.load_der_x509_certificate(data)
    except ValueError as exc:
        raise KasaException("invalid certificate value") from exc


def _check_key_cert_sign(
    policy: Any, certificate: x509.Certificate, key_usage: x509.KeyUsage | None
) -> None:
    """Refuse a CA certificate whose key usage does not allow signing others."""
    if key_usage is not None and not key_usage.key_cert_sign:
        raise ValueError("Intermediate certificate may not sign certificates")


def _load_root_ca_certificate() -> x509.Certificate:
    return x509.load_pem_x509_certificate(_TPAP_ROOT_CA_PEM.encode())


def _verify_dac_chain(
    dac_ca_certificate: x509.Certificate,
    dac_ica_certificate: x509.Certificate | None,
) -> None:
    """Check the DAC chain up to TP-Link's device root CA.

    As path validation does, which is how the app checks it: every
    certificate is within its validity and has no critical extension that
    isn't understood, the intermediate is a CA that may sign certificates,
    and each certificate names its issuer and carries its signature.
    """
    try:
        if dac_ica_certificate is not None:
            # The app validates the chain the device sends, so a sent
            # intermediate has to be the one that issued the certificate
            dac_ca_certificate.verify_directly_issued_by(dac_ica_certificate)
        verifier = (
            PolicyBuilder()
            .store(Store([_load_root_ca_certificate()]))
            .extension_policies(
                ca_policy=ExtensionPolicy.permit_all()
                .require_present(x509.BasicConstraints, Criticality.AGNOSTIC, None)
                .may_be_present(
                    x509.KeyUsage, Criticality.AGNOSTIC, _check_key_cert_sign
                ),
                ee_policy=ExtensionPolicy.permit_all(),
            )
            .build_client_verifier()
        )
        verifier.verify(
            dac_ca_certificate, [dac_ica_certificate] if dac_ica_certificate else []
        )
    except Exception as exc:
        raise KasaException(f"certificate chain verification failed: {exc}") from exc


def _verify_dac(dac_ca: str, dac_ica: str, dac_proof: str, message: bytes) -> None:
    """Check the DAC chain and the device's proof, its signature of the message.

    The intermediate certificate is optional.
    """
    ca_cert = _load_certificate(dac_ca)
    ica_cert = _load_certificate(dac_ica) if dac_ica else None
    _verify_dac_chain(ca_cert, ica_cert)
    public_key = ca_cert.public_key()
    if not isinstance(public_key, ec.EllipticCurvePublicKey):
        raise KasaException(
            f"unsupported proof public key type: {type(public_key).__name__}"
        )
    public_key.verify(base64.b64decode(dac_proof), message, ec.ECDSA(hashes.SHA256()))


class TpapTransport(BaseTransport):
    """Implementation of the TPAP encryption protocol.

    The login rules of the Tapo app's IoT client, for Tapo devices and the
    Kasa devices on the SMART protocol.
    """

    DEFAULT_PORT: int = 80
    DEFAULT_HTTPS_PORT: int = 4433
    # Errors on a /ds request that mean the device dropped the session, so the
    # protocol logs in again and resends. The apps' IoT, vacuum and Kasa clients
    # take -2402 (which -40420 and -40421 become there) and -2101 that way, the
    # camera client -40401 and -40421. Handled the same whatever the HTTP
    # status.
    SESSION_LOST_ERROR_CODES = frozenset(
        {
            SmartErrorCode.TPAP_INVALID_ARG,
            SmartErrorCode.ACCOUNT_ERROR,
            SmartErrorCode.TPAP_SLP_AUTH_TAG_SIG_FAIL,
            SmartErrorCode.TPAP_SESSION_TOKEN_INVALID,
            SmartErrorCode.SESSION_EXPIRED,
        }
    )
    COMMON_HEADERS = {"Content-Type": "application/json"}
    # PBKDF2-HMAC-SHA256 iteration count from an unauthenticated pake_register
    # response is otherwise unbounded and runs synchronously on the event loop;
    # cap it well above any realistic device value to prevent a pre-auth DoS.
    MAX_PAKE_ITERATIONS = 100_000
    # The iteration count when pake_register leaves it out.
    DEFAULT_PAKE_ITERATIONS = 10_000
    # Passcode types that log in with the MAC-derived default passcode
    DEFAULT_PASSCODE_TYPES = frozenset({"default_userpw", "setupcode"})
    # The only SPAKE2+ cipher suite and session cipher the apps offer
    CIPHER_SUITE = 1
    ENCRYPTION = "aes_128_ccm"

    #: The passcode type of the first announced pake values that match
    PASSCODE_TYPES: ClassVar[tuple[tuple[tuple[int, ...], str], ...]] = (
        ((0,), "default_userpw"),
        ((2, 5), "userpw"),
        ((3,), "shared_token"),
    )
    #: The passcode type when no announced pake value matches
    DEFAULT_PASSCODE_TYPE: ClassVar[str | None] = "default_userpw"
    #: The pake values that ask for the device's attestation, with tls 0
    DAC_PAKE: ClassVar[frozenset[int]] = frozenset({0, 5})
    #: Whether the secret is sent as it is when the device names no encoding
    PLAIN_SECRET_WITHOUT_EXTRA_CRYPT: ClassVar[bool] = False
    #: Whether a retryable error moves on to the next credential candidate
    NEXT_CANDIDATE_ON_RETRYABLE_ERROR: ClassVar[bool] = False

    def __init__(self, *, config: DeviceConfig) -> None:
        """Create the transport."""
        super().__init__(config=config)
        if self._credentials is None and self._credentials_hash:
            # BaseTransport kept the hash only if it has this transport's shape
            self._credentials = Credentials._from_plaintext_hash(self._credentials_hash)
        if (
            not self._credentials or self._credentials.username is None
        ) and not self._credentials_hash:
            # As the other transports: empty credentials, which log in only
            # with the device's default passcode
            self._credentials = Credentials()
        self._http_client: HttpClient = HttpClient(self._config)
        self._ssl_context: ssl.SSLContext | bool | None = None
        self._tpap = config.connection_type.tpap
        # The in-band discover goes to the host the transport was created for,
        # the login to the current host.
        self._bootstrap_url = URL.build(
            scheme="https" if config.connection_type.https else "http",
            host=self._host,
            port=self._port,
        )
        self._app_url: URL
        self._handshake_lock = asyncio.Lock()
        self._send_lock: asyncio.Lock = asyncio.Lock()
        # The login state, and the session once logged in
        self._encryption_session: TpapEncryptionSession | None = None
        self._ds_url: URL | None = None
        self._shared_key: bytes | None = None
        self._expected_dev_confirm: str | None = None
        self._dac_nonce_base64: str | None = None
        self._user_random: str | None = None
        self._reset_state()
        _LOGGER.debug("Created TPAP transport for %s", self._host)

    @property
    def default_port(self) -> int:
        """Default port for the transport."""
        connection_type = self._config.connection_type
        if port := connection_type.http_port:
            return port
        if connection_type.https:
            return self.DEFAULT_HTTPS_PORT
        return self.DEFAULT_PORT

    @property
    def credentials_hash(self) -> str | None:
        """The hashed credentials used by the transport."""
        if self._credentials and self._credentials.username:
            credentials_hash = {
                "un": self._credentials.username,
                "pwd": self._credentials.password,
            }
            return _b64(json_dumps(credentials_hash).encode())
        return self._credentials_hash

    @classmethod
    def is_transport_credentials_hash(cls, credentials_hash: str) -> bool:
        """Whether the hash has the shape this transport produces."""
        return Credentials._from_plaintext_hash(credentials_hash) is not None

    def _parameter_error(self, reason: str) -> KasaException:
        return KasaException(f"TPAP connection parameters for {self._host} {reason}")

    def _require_tpap(self) -> TpapParameters:
        tpap = self._tpap
        if tpap is None:
            raise self._parameter_error("are missing")
        return tpap

    def _require_mac(self, mac: str | None, purpose: str) -> str:
        digits = (mac or "").replace(":", "").replace("-", "")
        if len(digits) != 12 or any(char not in hexdigits for char in digits):
            raise self._parameter_error(f"require a valid device MAC {purpose}")
        return digits.upper()

    def _uses_https(self, tpap: TpapParameters) -> bool:
        """Whether the login goes over https: TLS modes 1 and 2, as in the app."""
        return tpap.tls in (1, 2)

    def _uses_verified_tls(self, tpap: TpapParameters) -> bool:
        """Whether the device certificate is checked: TLS mode 2, as in the app."""
        return tpap.tls == 2

    def _default_app_port(self, https: bool) -> int:
        """Return the login port when the device announces no TPAP port."""
        if https:
            return self.DEFAULT_HTTPS_PORT
        connection_type = self._config.connection_type
        # The advertised port only if it is not for https
        if connection_type.https or not connection_type.http_port:
            return self.DEFAULT_PORT
        return connection_type.http_port

    def _build_app_url(self, tpap: TpapParameters) -> URL:
        """Return the login URL for the device's TLS mode and TPAP port.

        A port_override wins over the port the device announces, as in the
        other transports.
        """
        https = self._uses_https(tpap)
        port = self._config.port_override or (
            tpap.port if tpap.port and tpap.port > 0 else None
        )
        return URL.build(
            scheme="https" if https else "http",
            host=self._host,
            port=port or self._default_app_port(https),
        )

    async def _get_ssl_context(self) -> ssl.SSLContext | bool:
        """Get or create the SSL context for the device's TLS mode."""
        if self._ssl_context is None:
            tpap = self._require_tpap()
            if not self._uses_https(tpap):
                self._ssl_context = False
            elif self._uses_verified_tls(tpap):
                mac = self._require_mac(tpap.mac, "to check the TLS certificate")
                loop = asyncio.get_running_loop()
                self._ssl_context = await loop.run_in_executor(
                    None, self._create_verified_ssl_context, mac
                )
            else:
                # Unverified TLS, shared with the other https transports
                self._ssl_context = await get_ssl_context()
        return self._ssl_context

    @staticmethod
    def _create_verified_ssl_context(mac: str) -> ssl.SSLContext:
        """Return a context that trusts TP-Link's device root CA only.

        It has the suites of the shared context, and the certificate has to
        name the device MAC.
        """
        context = create_ssl_context()
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=_TPAP_ROOT_CA_PEM)
        context.sslobject_class = _mac_checking_sslobject(mac)
        return context

    async def perform_handshake(self) -> None:
        """Perform the handshake."""
        async with self._handshake_lock:
            if self._encryption_session is not None:
                return

            self._reset_state()
            _LOGGER.debug("Starting handshake with %s", self._host)

            tpap = await self._get_tpap()
            self._check_settings(tpap)
            # The transport can reuse learned settings after a session reset.
            self._tpap = tpap
            self._app_url = self._build_app_url(tpap)
            _LOGGER.debug(
                "Using the TPAP login settings for %s: tls %s, port %s, pake %s, "
                "dac %s, url %s",
                self._host,
                tpap.tls,
                tpap.port,
                tpap.pake,
                tpap.dac,
                self._app_url,
            )
            await self.perform_login()

            _LOGGER.debug("Handshake with %s complete", self._host)

    def _check_settings(self, tpap: TpapParameters) -> None:
        """Refuse login settings that are missing or out of range."""
        if tpap.pake is None:
            raise self._parameter_error("require a pake list")
        if tpap.tls < 0:
            raise self._parameter_error("require a non-negative TLS mode")
        if tpap.port is not None and not 0 <= tpap.port <= 65535:
            raise self._parameter_error("have an invalid TPAP port")
        if self._uses_verified_tls(tpap):
            self._require_mac(tpap.mac, "to check the TLS certificate")

    async def _get_tpap(self) -> TpapParameters:
        """Return the login values, reading them from the device if unknown."""
        if self._tpap is not None:
            return self._tpap
        return await self._lookup_tpap()

    async def _lookup_tpap(self) -> TpapParameters:
        """Read login settings from an already selected non-camera TPAP endpoint."""
        https = self._bootstrap_url.scheme == "https"
        status, data = await self._http_client.post(
            self._bootstrap_url.with_path("/"),
            json={"method": "login", "params": {"sub_method": "discover"}},
            headers=self.COMMON_HEADERS,
            ssl=await get_ssl_context() if https else False,
        )
        if status != 200 or not isinstance(data, dict):
            raise self._parameter_error(
                f"could not be read from the device (HTTP {status})"
            )

        self._handle_login_error_code(data, "discover")
        result = self._require_result_dict(data, "discover")
        values = result.get("tpap")
        if not isinstance(values, dict):
            raise self._parameter_error("were not supplied by the device")

        mac = result.get("mac")
        tpap = TpapParameters._from_tpap_object(
            values, mac=None if mac is None else str(mac)
        )
        # The RV50 Pro Omni answers this https query with tls 0, though it
        # logs in with verified TLS
        return replace(tpap, tls=2) if https and tpap.tls == 0 else tpap

    async def _login(self, params: dict[str, Any], *, step_name: str) -> dict[str, Any]:
        body = {"method": "login", "params": params}
        ssl_context = await self._get_ssl_context()
        status, data = await self._http_client.post(
            self._app_url.with_path("/"),
            json=body,
            headers=self.COMMON_HEADERS,
            ssl=ssl_context,
        )
        _LOGGER.debug(
            "TPAP %s posted at %s. Host is %s, Response status is %s",
            step_name,
            datetime.now(),
            self._host,
            status,
        )
        reply = data if isinstance(data, dict) else None
        if status != 200:
            if reply and _as_int(reply.get("error_code")) is not None:
                # As the app's HTTP layer, a readable error code is the
                # device's answer
                self._handle_login_error_code(reply, step_name)
            raise KasaException(
                f"{self._host} responded with an unexpected "
                f"status code {status} to {step_name}"
            )
        if reply is None:
            raise self._unexpected_response(step_name, "not a JSON object")

        self._handle_login_error_code(reply, step_name)
        return self._require_result_dict(reply, step_name)

    def _unexpected_response(self, step: str, detail: str) -> KasaException:
        return KasaException(
            f"Device {self._host} responded with unexpected TPAP response "
            f"({detail}) to {step}"
        )

    def _int_field(
        self,
        result: dict[str, Any],
        field: str,
        step: str,
        *,
        low: int,
        high: int,
        default: int | None = None,
    ) -> int:
        """Return an integer field of a login reply, from low to high."""
        value = result.get(field)
        if value is None:
            if default is None:
                raise self._unexpected_response(step, f"missing {field}")
            value = default
        number = _as_int(value)
        if number is None or not low <= number <= high:
            raise self._unexpected_response(step, f"invalid {field}")
        return number

    def _require_result_dict(
        self, response: dict[str, Any], step: str
    ) -> dict[str, Any]:
        result = response.get("result")
        if not isinstance(result, dict):
            raise self._unexpected_response(step, "no result object")
        return result

    def _get_error_code(self, response: dict[str, Any]) -> SmartErrorCode:
        error_code_raw = response.get("error_code")
        try:
            return SmartErrorCode.from_int(error_code_raw)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Device %s received unknown error code: %s",
                self._host,
                error_code_raw,
            )
            return SmartErrorCode.INTERNAL_UNKNOWN_ERROR

    def _handle_login_error_code(self, response: dict[str, Any], step: str) -> None:
        """Handle the error code of a login step.

        The device counts every rejected pake_share toward a lockout (15 on a
        KH100), so a failed pake_share is never raised as retryable. A locked
        device answers every step, even discover, with ``error_info`` holding
        ``lockedMinute`` and ``remainAttempts``.
        """
        error_code = self._get_error_code(response)
        if error_code is SmartErrorCode.SUCCESS:
            return

        error_info = response.get("error_info")
        if not isinstance(error_info, dict):
            error_info = {}
        locked_minutes = _as_int(error_info.get("lockedMinute"))
        remain_attempts = _as_int(error_info.get("remainAttempts"))
        host = self._host
        if (locked_minutes or 0) > 0 or remain_attempts == 0:
            self._invalidate_session()
            msg = "Device blocked" + (
                f" for {locked_minutes * 60} seconds" if locked_minutes else ""
            )
            raise DeviceError(msg, error_code=SmartErrorCode.DEVICE_BLOCKED)

        if step == "pake_share":
            self._invalidate_session()
            msg = f"Error in {step}: {host}: {error_code.name}({error_code.value})"
            if (
                error_code is SmartErrorCode.STAT_ACCESS_ERROR
                or error_code in SMART_AUTHENTICATION_ERRORS
            ):
                raise AuthenticationError(msg, error_code=error_code)
            raise DeviceError(msg, error_code=error_code)

        # Nothing has been proven before pake_share, so these steps may be retried.
        self._handle_response_error_code(response, f"Error in {step}")

    def _handle_response_error_code(self, response: dict[str, Any], msg: str) -> None:
        """Handle response errors to request reauth etc."""
        error_code = self._get_error_code(response)
        if error_code is SmartErrorCode.SUCCESS:
            return

        msg = f"{msg}: {self._host}: {error_code.name}({error_code.value})"
        if error_code in SMART_RETRYABLE_ERRORS:
            raise _RetryableError(msg, error_code=error_code)
        if error_code in SMART_AUTHENTICATION_ERRORS:
            self._invalidate_session()
            raise AuthenticationError(msg, error_code=error_code)
        raise DeviceError(msg, error_code=error_code)

    async def perform_login(self) -> None:
        """Log in, trying one credential candidate at a time."""
        passcode_type = self._get_passcode_type()
        if passcode_type is None:
            raise self._parameter_error("have no supported pake passcode type")

        candidate_secrets = self._get_candidate_secrets(passcode_type)
        if not candidate_secrets:
            raise AuthenticationError(
                f"Credentials must be supplied to connect to {self._host}"
            )
        if passcode_type not in self.DEFAULT_PASSCODE_TYPES:
            self._check_owner()

        candidate_count = len(candidate_secrets)
        for attempt, candidate_secret in enumerate(
            candidate_secrets, start=1
        ):  # pragma: no branch
            # Only the device's answer moves on to the next candidate, as in the
            # app; any other error ends the login
            try:
                await self.try_login(passcode_type, candidate_secret)
            except _RetryableError as exc:
                if not self.NEXT_CANDIDATE_ON_RETRYABLE_ERROR:
                    # The protocol logs in again
                    raise
                error: DeviceError = exc
            except DeviceError as exc:
                if exc.error_code is SmartErrorCode.DEVICE_BLOCKED:
                    raise
                error = exc
            else:
                _LOGGER.debug(
                    "Credentials match (candidate %d/%d)",
                    attempt,
                    candidate_count,
                )
                return
            if attempt == candidate_count:
                if candidate_count > 1:
                    _LOGGER.debug(
                        "All %d credential candidates failed for %s",
                        candidate_count,
                        self._host,
                    )
                raise error
            _LOGGER.debug(
                "Credential candidate %d/%d failed for %s: %s",
                attempt,
                candidate_count,
                self._host,
                error,
            )

    async def try_login(self, passcode_type: str, candidate_secret: str) -> None:
        """Log in with one credential: pake_register, then pake_share.

        A rejected pake_share counts toward the device's lockout.
        """
        self._shared_key = None
        self._expected_dev_confirm = None
        self._dac_nonce_base64 = None
        self._user_random = _b64(secrets.token_bytes(32))
        register_params = {
            "sub_method": "pake_register",
            "username": self._get_register_username(),
            "user_random": self._user_random,
            "cipher_suites": [self.CIPHER_SUITE],
            "encryption": [self.ENCRYPTION],
            "passcode_type": passcode_type,
        }
        register_result = await self._login(register_params, step_name="pake_register")
        _LOGGER.debug(
            "TPAP pake_register success at %s. Host is %s",
            datetime.now(),
            self._host,
        )
        credentials_string = self._resolve_credentials(
            register_result,
            candidate_secret,
            passcode_type=passcode_type,
        )
        share_params = self._build_share_params_from_register(
            register_result, credentials_string
        )
        if self._use_dac_certification():
            self._dac_nonce_base64 = _b64(secrets.token_bytes(32))
            share_params["dac_nonce"] = self._dac_nonce_base64

        try:
            share_result = await self._login(share_params, step_name="pake_share")
        except (TimeoutError, _ConnectionError) as exc:
            # The device may have counted the proof, so the login isn't repeated
            raise KasaException(
                f"Device {self._host} sent no answer to pake_share: {exc}"
            ) from exc
        self._establish_session_from_share_result(share_result)

    def _check_owner(self) -> None:
        """Refuse to try the account on a device another account owns.

        Discovery gives the md5 of the owning account's user name. Like the
        Tapo app, the account is only tried on a device it owns, as the
        device would refuse it and count that toward its lockout.
        """
        owner = (self._require_tpap().owner or "").lower()
        creds = self._credentials
        username = ((creds.username if creds else "") or "").strip()
        if not owner or not username:
            return
        names = {username, username.lower()}
        if "@" not in username:
            # An account registered with a phone number logs in locally as
            # <number>@tplink.id
            names |= {f"{name}@tplink.id" for name in names}
        if owner not in {_md5_hex(name) for name in names}:
            raise AuthenticationError(
                f"Device {self._host} is owned by another TP-Link account, "
                "check that your e-mail is correct"
            )

    def _get_register_username(self) -> str:
        return _md5_hex("admin")

    def _use_dac_certification(self) -> bool:
        # Attestation with tls 0 and dac, for the pake values the client asks
        # it for
        tpap = self._require_tpap()
        if tpap.tls != 0 or not tpap.dac:
            return False
        return bool(self.DAC_PAKE.intersection(tpap.pake or ()))

    def _get_passcode_type(self) -> str | None:
        # The handshake has checked that the device announced a pake list
        pake = set(self._require_tpap().pake or ())
        for pake_values, passcode_type in self.PASSCODE_TYPES:
            if pake.intersection(pake_values):
                return passcode_type
        return self.DEFAULT_PASSCODE_TYPE

    def _get_candidate_secrets(self, passcode_type: str) -> list[str]:
        if passcode_type in self.DEFAULT_PASSCODE_TYPES:
            mac = self._require_mac(
                self._require_tpap().mac, "for the default passcode"
            )
            return [self.generate_default_passcode(mac)]
        password = (self._credentials.password if self._credentials else "") or ""
        if not password:
            # Each candidate is a login the device counts toward its lockout
            return []
        return [password]

    def _get_credential_username(self, *, default_passcode: bool) -> str:
        if default_passcode:
            return ""
        return (self._credentials.username if self._credentials else "") or ""

    def _resolve_credentials(
        self,
        register_result: dict[str, Any],
        candidate_secret: str,
        *,
        passcode_type: str,
    ) -> str:
        default_passcode = passcode_type in self.DEFAULT_PASSCODE_TYPES
        if default_passcode and self._use_dac_certification():
            # With the attestation the device takes the default passcode as
            # it is; otherwise it is encoded as extra_crypt says, without a
            # user name
            return candidate_secret
        extra_crypt = register_result.get("extra_crypt")
        if extra_crypt is not None and not isinstance(extra_crypt, dict):
            raise self._unexpected_response("pake_register", "invalid extra_crypt")
        extra_crypt = extra_crypt or {}
        crypt_type = extra_crypt.get("type")
        if crypt_type is not None and not isinstance(crypt_type, str):
            raise self._unexpected_response("pake_register", "invalid extra_crypt type")
        if self.PLAIN_SECRET_WITHOUT_EXTRA_CRYPT and not extra_crypt:
            return candidate_secret
        username = self._get_credential_username(default_passcode=default_passcode)
        mac = self._require_tpap().mac or ""
        mac_no_colon = _normalize_mac(mac)
        crypt_params = extra_crypt.get("params")
        if (
            username
            and crypt_type
            and crypt_type.lower() == "password_shadow"
            and isinstance(crypt_params, dict)
            and self._passwd_id(crypt_params) == 3
        ):
            mac_no_colon = self._require_mac(mac, "for the device's password encoding")
        try:
            return self.generate_credential(
                extra_crypt, username, candidate_secret, mac_no_colon
            )
        except KasaException as exc:
            raise KasaException(
                f"Error trying to encode the password for device {self._host}: {exc}"
            ) from exc

    def _build_share_params_from_register(
        self, register_result: dict[str, Any], credentials_string: str
    ) -> dict[str, Any]:
        if TYPE_CHECKING:
            assert self._user_random is not None

        dev_random = str(register_result.get("dev_random") or "")
        dev_salt = str(register_result.get("dev_salt") or "")
        dev_share = str(register_result.get("dev_share") or "")
        for field, value in (
            ("dev_random", dev_random),
            ("dev_salt", dev_salt),
            ("dev_share", dev_share),
        ):
            if not value:
                raise self._unexpected_response("pake_register", f"missing {field}")

        suite_type = register_result.get("cipher_suites")
        if type(suite_type) is not int:
            # Not the suite number: missing, or JSON true, a float or a string
            raise self._unexpected_response("pake_register", "invalid cipher_suites")
        if suite_type != self.CIPHER_SUITE:
            # The client offered suite 1 only, as the apps do
            raise self._unexpected_response(
                "pake_register", f"unsupported cipher suite {suite_type}"
            )

        iterations = self._int_field(
            register_result,
            "iterations",
            "pake_register",
            low=1,
            high=self.MAX_PAKE_ITERATIONS,
            default=self.DEFAULT_PAKE_ITERATIONS,
        )

        encryption = str(register_result.get("encryption") or "")
        if not encryption:
            raise self._unexpected_response("pake_register", "missing encryption")
        if encryption != self.ENCRYPTION:
            # The client offered AES-128-CCM only, as the apps do
            raise self._unexpected_response(
                "pake_register", f"unsupported session cipher {encryption}"
            )

        try:
            user_share, user_confirm, expected_dev_confirm, self._shared_key = (
                self.generate_share(
                    credentials_string.encode(),
                    _b64decode(dev_salt),
                    iterations,
                    base64.b64decode(self._user_random),
                    _b64decode(dev_random),
                    _b64decode(dev_share),
                )
            )
        except ValueError as exc:
            raise self._unexpected_response("pake_register", "invalid values") from exc
        self._expected_dev_confirm = _b64(expected_dev_confirm)
        return {
            "sub_method": "pake_share",
            "user_share": _b64(user_share),
            "user_confirm": _b64(user_confirm),
        }

    def _verify_dac_proof(self, share_result: dict[str, Any]) -> None:
        """Verify DAC certificate chain and proof signature.

        Called when the attestation was asked for. A reply without the
        certificate or the proof fails; the intermediate is optional.
        """
        try:
            dac_ca = str(share_result.get("dac_ca") or "")
            dac_ica = str(share_result.get("dac_ica") or "")
            dac_proof = str(share_result.get("dac_proof") or "")
            if not dac_ca or not dac_proof:
                raise KasaException("no certificate or proof")
            if TYPE_CHECKING:
                assert self._shared_key is not None
                assert self._dac_nonce_base64 is not None

            _verify_dac(
                dac_ca,
                dac_ica,
                dac_proof,
                self._shared_key + base64.b64decode(self._dac_nonce_base64),
            )
        except InvalidSignature as exc:
            raise self._dac_error("invalid proof signature") from exc
        except Exception as exc:
            raise self._dac_error(str(exc)) from exc

    def _dac_error(self, reason: str) -> KasaException:
        return KasaException(
            f"Error trying to verify device {self._host} DAC: {reason}"
        )

    def _establish_session_from_share_result(
        self, share_result: dict[str, Any]
    ) -> None:
        dev_confirm = str(share_result.get("dev_confirm") or "")
        if not dev_confirm:
            raise self._unexpected_response("pake_share", "missing dev_confirm")
        # base64 is case-sensitive, so the strings are compared exactly
        if not hmac.compare_digest(
            dev_confirm.encode(), (self._expected_dev_confirm or "").encode()
        ):
            raise KasaException(
                f"Device {self._host} sent a pake_share response with an "
                "invalid dev_confirm"
            )

        if self._use_dac_certification():
            self._verify_dac_proof(share_result)

        session_id = str(share_result.get("stok") or "")
        if not session_id:
            raise self._unexpected_response("pake_share", "missing stok")
        if TYPE_CHECKING:
            assert self._shared_key is not None
        sequence = self._int_field(
            share_result, "start_seq", "pake_share", low=0, high=0xFFFFFFFF
        )

        self._encryption_session = TpapEncryptionSession(self._shared_key, sequence)
        self._ds_url = URL(f"{self._app_url}/stok={session_id}/ds")

    async def send(self, request: str) -> dict[str, Any]:
        """Send the request."""
        if self._encryption_session is None:
            await self.perform_handshake()

        async with self._send_lock:
            session, ds_url = self._encryption_session, self._ds_url
            if session is None or ds_url is None:
                raise KasaException(
                    f"Device {self._host} has no established TPAP session"
                )
            payload, seq = session.encrypt(request)
            headers = {"Content-Type": "application/octet-stream"}
            ssl_context = await self._get_ssl_context()
            status, data = await self._http_client.post(
                ds_url,
                data=payload,
                headers=headers,
                ssl=ssl_context,
            )
            if TYPE_CHECKING:
                assert isinstance(data, bytes)
            msg = (
                f"Host is {self._host}, Sequence is {seq}, "
                f"Response status is {status}, Request was {request}"
            )
            if status != 200:
                # Debug, not error: a dropped session is logged in again
                _LOGGER.debug("Device %s query failed: %s", self._host, msg)
                self._raise_if_session_lost(self._json_reply(data))
                raise KasaException(
                    f"Device {self._host} responded with {status} to "
                    f"request with seq {seq}"
                )
            _LOGGER.debug("Device %s query posted %s", self._host, msg)

        if (reply := self._json_reply(data)) is not None:
            # A device that dropped the session cannot encrypt its answer, so
            # a plain reply can report an error, but it is never the answer:
            # that is always encrypted, and taking a plain one would let
            # anyone on the path answer for the device.
            self._raise_if_session_lost(reply)
            if "error_code" in reply:
                self._handle_response_error_code(reply, "Error sending message")
            raise KasaException(
                f"Device {self._host} sent an unencrypted response to "
                f"request with seq {seq}"
            )
        if len(data) < 4 + TpapEncryptionSession.TAG_LEN:
            raise KasaException(
                f"Device {self._host} sent a response that is not a TPAP "
                f"message ({len(data)} bytes) to request with seq {seq}"
            )
        try:
            plaintext = session.decrypt(data, seq)
        except InvalidTag as ex:
            raise KasaException(
                f"Device {self._host} sent a response with an invalid "
                f"signature for request with seq {seq}"
            ) from ex
        _LOGGER.debug("Device %s query response received", self._host)
        if (response := self._json_reply(plaintext)) is None:
            raise KasaException(
                f"Device {self._host} responded with unexpected TPAP response "
                f"to request with seq {seq}"
            )
        return response

    @staticmethod
    def _json_reply(data: bytes) -> dict[str, Any] | None:
        """Return the reply if it is a plain JSON object, else None."""
        try:
            reply = json_loads(data.decode())
        except (UnicodeDecodeError, ValueError):
            return None
        return reply if isinstance(reply, dict) else None

    def _raise_if_session_lost(self, reply: dict[str, Any] | None) -> None:
        """Drop the session and raise a retryable error if the device dropped it."""
        if reply is None:
            return
        error_code = _as_int(reply.get("error_code", reply.get("err_code")))
        if error_code not in self.SESSION_LOST_ERROR_CODES:
            return
        self._reset_state()
        smart_error_code = SmartErrorCode.from_int(error_code)
        raise _RetryableError(
            f"{self._host} responded with {smart_error_code} to request, "
            "session expired",
            error_code=smart_error_code,
        )

    async def close(self) -> None:
        """Close the http client and reset internal state."""
        await self.reset()
        await self._http_client.close()

    async def reset(self) -> None:
        """Reset internal transport state."""
        self._reset_state()

    def _reset_state(self) -> None:
        """Drop the session and the TLS context, keeping the login values."""
        self._ssl_context = None
        self._invalidate_session()

    def _invalidate_session(self) -> None:
        """Drop the session and the login state, keeping the login values."""
        self._encryption_session = None
        self._ds_url = None
        self._shared_key = None
        self._expected_dev_confirm = None
        self._dac_nonce_base64 = None
        self._user_random = None

    @staticmethod
    def generate_share(
        credential: bytes,
        salt: bytes,
        iterations: int,
        user_random: bytes,
        dev_random: bytes,
        dev_share: bytes,
    ) -> tuple[bytes, bytes, bytes, bytes]:
        """Return the SPAKE2+ values of the pake_share step.

        That is ``(user_share, user_confirm, dev_confirm, shared_key)``, where
        ``dev_confirm`` is the confirmation the device has to answer with. An
        invalid device share raises ValueError.
        """
        w0, w1 = _spake2p_w0_w1(credential, salt, iterations)
        context = hashlib.sha256(_PAKE_CONTEXT_TAG + user_random + dev_random).digest()
        x = secrets.randbelow(_P256_ORDER - 1) + 1
        return _spake2p_share(w0, w1, x, dev_share, context)

    @staticmethod
    def generate_default_passcode(mac: str) -> str:
        """Return the default passcode, derived from the device MAC."""
        mac_bytes = bytes.fromhex(_normalize_mac(mac))
        seed = b"GqY5o136oa4i6VprTlMW2DpVXxmfW8"
        ikm = seed + mac_bytes[3:6] + mac_bytes[0:3]
        return (
            _hkdf(
                ikm,
                32,
                b"tp-kdf-info-default-passcode",
                salt=b"tp-kdf-salt-default-passcode",
            )
            .hex()
            .upper()
        )

    @staticmethod
    def _passwd_id(params: dict[str, Any]) -> int | None:
        """Return the passwd_id of password_shadow params, None if unreadable."""
        return _as_int(params.get("passwd_id", 0))

    @staticmethod
    def generate_credential(
        extra_crypt: dict | None, username: str, passcode: str, mac_no_colon: str
    ) -> str:
        """Return the passcode encoded as the device's ``extra_crypt`` asks."""
        if not extra_crypt:
            return f"{username}/{passcode}" if username else passcode

        crypt_type = (extra_crypt.get("type") or "").lower()
        params = extra_crypt.get("params")
        if params is None:
            # A type without params falls back to user/password.
            return f"{username}/{passcode}" if username else passcode
        if not isinstance(params, dict):
            raise KasaException("invalid params")

        if crypt_type == "password_shadow":
            passwd_id = TpapTransport._passwd_id(params)
            if passwd_id is None:
                raise KasaException("invalid passwd_id")
            prefix = str(params.get("passwd_prefix", "") or "")
            if passwd_id == 1:
                return _md5_crypt(passcode, prefix) or passcode
            if passwd_id == 2:
                return _sha1_hex(passcode)
            if passwd_id == 3:
                return _sha1_username_mac_shadow(username, mac_no_colon, passcode)
            if passwd_id == 5:
                return _sha256_crypt(passcode, prefix) or passcode
            return passcode

        if crypt_type == "password_authkey":
            tmpkey = str(params.get("authkey_tmpkey", "") or "")
            dictionary = str(params.get("authkey_dictionary", "") or "")
            if tmpkey and dictionary:
                return _authkey_mask(passcode, tmpkey, dictionary)
            return passcode

        if crypt_type == "password_sha_with_salt":
            sha_name = _as_int(params.get("sha_name", -1))
            if sha_name is None:
                raise KasaException("invalid sha_name")
            sha_salt_b64 = str(params.get("sha_salt", "") or "")
            username_hint = "admin" if sha_name == 0 else "user"
            try:
                decoded_salt = _b64decode(sha_salt_b64).decode()
            except ValueError as exc:
                raise KasaException("invalid sha_salt") from exc
            return hashlib.sha256(
                (username_hint + decoded_salt + passcode).encode()
            ).hexdigest()

        return f"{username}/{passcode}" if username else passcode


class TpapKasaTransport(TpapTransport):
    """TPAP as the Kasa app's client uses it, for Kasa devices on IOT."""

    # Kasa devices take the password whenever pake has 2, so 2 wins over 0,
    # and anything else gets the default. pake 5 is the app's account sync
    # after the login, not a login choice.
    PASSCODE_TYPES = (
        ((2,), "userpw"),
        ((3,), "shared_token"),
    )
    DAC_PAKE = frozenset({0})

    def _uses_https(self, tpap: TpapParameters) -> bool:
        """Whether the login goes over https: any TLS mode but 0."""
        return tpap.tls != 0

    def _uses_verified_tls(self, tpap: TpapParameters) -> bool:
        """Whether the device certificate is checked: TLS mode 2 and above."""
        return tpap.tls >= 2

    def _default_app_port(self, https: bool) -> int:
        """Return 80, whatever the scheme."""
        return self.DEFAULT_PORT


class TpapVacuumTransport(TpapTransport):
    """TPAP as the Tapo app's client for vacuums uses it."""

    PASSCODE_TYPES = (
        ((0,), "default_userpw"),
        ((2,), "userpw"),
        ((3,), "shared_token"),
    )
    DAC_PAKE = frozenset({0})

    def _default_app_port(self, https: bool) -> int:
        """Return 4433 for https; over http the advertised port, else 443."""
        if https:
            return self.DEFAULT_HTTPS_PORT
        return self._config.connection_type.http_port or 443


class TpapCameraTransport(TpapTransport):
    """TPAP as the Tapo app's camera client uses it.

    For cameras, doorbells and the camera hubs (H200, H500), which are
    SMART.TAPOHUB over https.
    """

    # Cameras are always https, on their own port
    DEFAULT_PORT = 443
    DEFAULT_HTTPS_PORT = 443
    # A camera's setup code is only known while it is being set up, so on
    # the LAN pake 1 logs in with the default passcode
    PASSCODE_TYPES = (
        ((2,), "userpw"),
        ((1,), "setupcode"),
        ((0,), "default_userpw"),
        ((3,), "shared_token"),
    )
    DEFAULT_PASSCODE_TYPE = None
    DAC_PAKE = frozenset()
    PLAIN_SECRET_WITHOUT_EXTRA_CRYPT = True
    # Like the app's camera client, go on to the next password hash
    NEXT_CANDIDATE_ON_RETRYABLE_ERROR = True

    def _uses_https(self, tpap: TpapParameters) -> bool:
        """Whether the login goes over https: always for cameras."""
        return True

    async def _get_tpap(self) -> TpapParameters:
        """Return the login values; cameras refuse the in-band discover."""
        return self._require_tpap()

    def _default_app_port(self, https: bool) -> int:
        """Return the camera's advertised port, else 443."""
        return self._config.connection_type.http_port or self.DEFAULT_HTTPS_PORT

    def _get_register_username(self) -> str:
        # Cameras hash the user name as user_hash_type says
        if self._require_tpap().user_hash_type == 1:
            return _sha256_hex_upper("admin")
        return _md5_hex("admin")

    def _get_candidate_secrets(self, passcode_type: str) -> list[str]:
        if passcode_type in self.DEFAULT_PASSCODE_TYPES:
            return super()._get_candidate_secrets(passcode_type)
        password = (self._credentials.password if self._credentials else "") or ""
        if not password:
            # Each candidate is a login the device counts toward its lockout
            return []
        if passcode_type == "shared_token":
            return [_md5_hex(password)]
        return list(dict.fromkeys([_md5_hex(password), _sha256_hex_upper(password)]))

    def _get_credential_username(self, *, default_passcode: bool) -> str:
        return ""


class TpapEncryptionSession:
    """An established TPAP session: AES-128-CCM, its key, nonce and sequence."""

    TAG_LEN = 16
    NONCE_LEN = 12
    KEY_LEN = 16

    def __init__(self, shared_key: bytes, start_seq: int) -> None:
        key, self._base_nonce = self.key_nonce_from_shared(shared_key)
        self._cipher = AESCCM(key, tag_length=self.TAG_LEN)
        self._sequence = start_seq

    @classmethod
    def key_nonce_from_shared(cls, shared_key: bytes) -> tuple[bytes, bytes]:
        """Derive the session key and base nonce with HKDF-SHA256."""
        return (
            _hkdf(
                shared_key,
                cls.KEY_LEN,
                b"tp-kdf-info-aes128-key",
                salt=b"tp-kdf-salt-aes128-key",
            ),
            _hkdf(
                shared_key,
                cls.NONCE_LEN,
                b"tp-kdf-info-aes128-iv",
                salt=b"tp-kdf-salt-aes128-iv",
            ),
        )

    def _nonce(self, seq: int) -> bytes:
        return self._base_nonce[:-4] + seq.to_bytes(4, "big")

    def encrypt(self, payload: bytes | str) -> tuple[bytes, int]:
        """Encrypt the message."""
        seq = self._sequence
        plaintext = payload.encode() if isinstance(payload, str) else payload
        encrypted = self._cipher.encrypt(self._nonce(seq), plaintext, None)
        self._sequence = seq + 1
        return seq.to_bytes(4, "big") + encrypted, seq

    def decrypt(self, payload: bytes, request_seq: int) -> bytes:
        """Decrypt the message."""
        response_seq = int.from_bytes(payload[:4], "big")
        if response_seq != request_seq:
            _LOGGER.debug(
                "Device returned unexpected rseq %d (expected %d)",
                response_seq,
                request_seq,
            )
        return self._cipher.decrypt(self._nonce(response_seq), payload[4:], None)
