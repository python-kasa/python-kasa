"""SRP-6a client used by the Tapo BLE onboarding handshake.

The device uses the RFC 5054 3072-bit group with SHA-512. The proofs follow
TP-Link's own variant: M1 hashes ``H(N) xor H(g)`` with both values padded to
the group size, and the session key is the SHA-512 digest of the padded
premaster secret.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from ..exceptions import AuthenticationError

N = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74"
    "020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437"
    "4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05"
    "98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB"
    "9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF695581718"
    "3995497CEA956AE515D2261898FA051015728E5A8AAAC42DAD33170D04507A33"
    "A85521ABDF1CBA64ECFB850458DBEF0A8AEA71575D060C7DB3970F85A6E1E4C7"
    "ABF5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6BF12FFA06D98A0864"
    "D87602733EC86A64521F2B18177B200CBBE117577A615D6C770988C0BAD946E2"
    "08E24FA074E5AB3143DB5BFCE0FD108E4B82D120A93AD2CAFFFFFFFFFFFFFFFF",
    16,
)
G = 5
N_LEN = 384

#: The onboarding login always uses this username.
USERNAME = b"admin"
#: Credentials the Tapo app uses during quick setup, before any cloud binding.
SETUP_EMAIL = "test@tp-link.net"
SETUP_PASSWORD = "test"  # noqa: S105 - published default of the setup flow


def pad(value: int) -> bytes:
    """Encode *value* big-endian, padded to the group size."""
    return value.to_bytes(N_LEN, "big")


def sha512(*parts: bytes) -> bytes:
    """Return the SHA-512 digest of the concatenated *parts*."""
    digest = hashlib.sha512()
    for part in parts:
        digest.update(part)
    return digest.digest()


def derive_password(email: str = SETUP_EMAIL, password: str = SETUP_PASSWORD) -> bytes:
    """Return the SRP password: SHA256(SHA1(email) || SHA1(password)).

    Without arguments this is the setup login of an unbound device. For a device
    bound to a TP-Link account, pass that account; the result equals the KLAP
    local authentication hash.
    """
    return hashlib.sha256(
        hashlib.sha1(email.encode()).digest()  # noqa: S324 - protocol-defined
        + hashlib.sha1(password.encode()).digest()  # noqa: S324 - protocol-defined
    ).digest()


def auth_hash(username: str, password: str) -> bytes:
    """Return the login secret of a device bound to the given TP-Link account."""
    return derive_password(username, password)


def compute_x(salt: bytes, username: bytes, password: bytes) -> int:
    """Return the private key ``x = H(salt | H(I ":" P))``."""
    return int.from_bytes(sha512(salt, sha512(username, b":", password)), "big")


def multiplier() -> int:
    """Return ``k = H(N | g)`` with both values padded."""
    return int.from_bytes(sha512(pad(N), pad(G)), "big")


def scrambler(a_pub: int, b_pub: int) -> int:
    """Return ``u = H(A | B)`` with both values padded."""
    return int.from_bytes(sha512(pad(a_pub), pad(b_pub)), "big")


def client_proof(
    username: bytes, salt: bytes, a_pub: int, b_pub: int, key: bytes
) -> bytes:
    """Return ``M1 = H(H(N) xor H(g) | H(I) | salt | A | B | K)``."""
    h_ng = bytes(x ^ y for x, y in zip(sha512(pad(N)), sha512(pad(G)), strict=True))
    return sha512(h_ng, sha512(username), salt, pad(a_pub), pad(b_pub), key)


def server_proof(a_pub: int, m1: bytes, key: bytes) -> bytes:
    """Return ``M2 = H(A | M1 | K)``."""
    return sha512(pad(a_pub), m1, key)


class SrpClient:
    """Client side of one SRP-6a exchange."""

    def __init__(
        self,
        username: bytes = USERNAME,
        password: bytes | None = None,
        private: int | None = None,
    ) -> None:
        self.username = username
        self._password = password if password is not None else derive_password()
        self._private = private if private is not None else secrets.randbits(256)
        self.public = pow(G, self._private, N)
        self.key = b""
        self._proof = b""

    def fresh(self) -> SrpClient:
        """Return a client with the same credentials and a new private value."""
        return SrpClient(self.username, self._password)

    def process_challenge(self, salt: bytes, b_pub: int) -> bytes:
        """Consume the device salt and public value, return the client proof."""
        if not 0 < b_pub < N:
            raise AuthenticationError("Device sent an invalid SRP public value")
        x = compute_x(salt, self.username, self._password)
        u = scrambler(self.public, b_pub)
        if u == 0:
            raise AuthenticationError("SRP scrambling parameter is zero")
        base = (b_pub - multiplier() * pow(G, x, N)) % N
        premaster = pow(base, self._private + u * x, N)
        self.key = sha512(pad(premaster))
        self._proof = client_proof(self.username, salt, self.public, b_pub, self.key)
        return self._proof

    def verify_server(self, proof: bytes) -> None:
        """Raise unless *proof* is the device's valid M2."""
        expected = server_proof(self.public, self._proof, self.key)
        if not hmac.compare_digest(expected, proof):
            raise AuthenticationError("Device SRP proof verification failed")
