"""Simulated device speaking the BLE onboarding protocol."""

from __future__ import annotations

import base64
import json
import secrets
import zlib

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from kasa.ble import srp
from kasa.ble.framing import HEADER_LEN, pack_frame, payload_length, verify_frame
from kasa.ble.session import (
    _APP_KEY_INFO,
    _DEVICE_KEY_INFO,
    _derive,
    _nonce,
)

DEVICE_INFO = {
    "model": "L430C",
    "mac": "02-00-00-00-10-43",
    "ip": "0.0.0.0",  # noqa: S104 - value reported by an unconfigured device
    "ssid": "",
    "nickname": base64.b64encode(b"Tapo smart bulb").decode(),
}
NETWORKS: list[dict[str, str | int]] = [
    {"ssid": "HomeWiFi", "key_type": "wpa2_psk", "signal_level": 2},
    {"ssid": "Guest", "key_type": "none", "signal_level": 1},
    {"ssid": "Neighbour", "key_type": "wpa2_psk", "signal_level": 1},
]


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class FakeDevice:
    """Device side of the protocol, driven through the BleLink interface."""

    def __init__(
        self,
        *,
        compress: bool = False,
        page_size: int = 2,
        auth_hash: bytes | None = None,
    ) -> None:
        self.compress = compress
        self.page_size = page_size
        self.requests: list[dict] = []
        self.wifi: dict | None = None
        self.rebooted: dict | None = None
        self.status_polls = 0
        # The order an L430C reports after set_wifi_info.
        self.wifi_states = ["connecting", "config_ip", "connected"]
        self.bad_proof = False
        #: Handshake error code returned instead of the login challenge.
        self.handshake_error: int | None = None
        #: Reject the next proof with a parameter error, as an L430C does on
        #: the first login after a previous session.
        self.stale_session: int | None = None
        #: Resend the previous encrypted reply before each new one, as a reply
        #: to a timed-out request would arrive.
        self.late_replies = False
        #: Rewrites the raw reply frame of the next encrypted request.
        self.tamper = None
        self._last_reply: bytes | None = None
        self._outbox: list[bytes] = []
        self._salt = secrets.token_bytes(16)
        # A device bound to an account derives its verifier from that account.
        password = auth_hash if auth_hash is not None else srp.derive_password()
        x = srp.compute_x(self._salt, srp.USERNAME, password)
        self._verifier = pow(srp.G, x, srp.N)
        self._private = secrets.randbits(256)
        self._public = (
            srp.multiplier() * self._verifier + pow(srp.G, self._private, srp.N)
        ) % srp.N
        self._key = b""
        self._a_pub = 0

    async def write_frame(self, payload: bytes) -> None:
        frame = pack_frame(payload)
        header, body = frame[:HEADER_LEN], frame[HEADER_LEN:]
        assert payload_length(header) == len(body)
        verify_frame(header, body)
        request = json.loads(body)
        reply = json.dumps(self._handle(request)).encode()
        if request["method"] != "secure_pass_through":
            self._outbox.append(reply)
            return
        if self.late_replies and self._last_reply is not None:
            self._outbox.append(self._last_reply)
        self._last_reply = reply
        if self.tamper is not None:
            reply, self.tamper = self.tamper(reply), None
        self._outbox.append(reply)

    async def read_frame(self) -> bytes:
        return self._outbox.pop(0)

    def _handle(self, request: dict) -> dict:
        params = request["params"]
        if request["method"] == "login" and params["state"] == 1:
            if self.handshake_error is not None:
                return {"error_code": self.handshake_error}
            return {
                "error_code": 0,
                "result": {
                    "state": 2,
                    "salt": _b64(self._salt),
                    "pk": _b64(srp.pad(self._public)),
                    "comp": 1 if self.compress else 0,
                },
            }
        if request["method"] == "login" and params["state"] == 3:
            return self._confirm(params)
        assert request["method"] == "secure_pass_through"
        return self._pass_through(params)

    def _confirm(self, params: dict) -> dict:
        if self.stale_session:
            code, self.stale_session = self.stale_session, None
            return {"result": {"type": 0}, "error_code": code}
        self._a_pub = int.from_bytes(base64.b64decode(params["pk"]), "big")
        u = srp.scrambler(self._a_pub, self._public)
        premaster = pow(
            self._a_pub * pow(self._verifier, u, srp.N), self._private, srp.N
        )
        self._key = srp.sha512(srp.pad(premaster))
        m1 = srp.client_proof(
            srp.USERNAME, self._salt, self._a_pub, self._public, self._key
        )
        if base64.b64decode(params["proof"]) != m1:
            return {"error_code": -1501}
        m2 = srp.server_proof(self._a_pub, m1, self._key)
        if self.bad_proof:
            m2 = bytes(len(m2))
        return {"error_code": 0, "result": {"state": 4, "proof": _b64(m2)}}

    def _pass_through(self, envelope: dict) -> dict:
        seq = envelope["seq"]
        app = ChaCha20Poly1305(_derive(self._key, _APP_KEY_INFO))
        clear = app.decrypt(
            _nonce(seq),
            base64.b64decode(envelope["data"]) + base64.b64decode(envelope["tag"]),
            None,
        )
        if self.compress:
            assert envelope["data_len"] > 0
            clear = zlib.decompress(clear)
        request = json.loads(clear)
        self.requests.append(request)
        reply = json.dumps(self._dispatch(request)).encode()
        if self.compress:
            reply = zlib.compress(reply)
        sealed = ChaCha20Poly1305(_derive(self._key, _DEVICE_KEY_INFO)).encrypt(
            _nonce(seq), reply, None
        )
        return {
            "error_code": 0,
            "result": {
                "seq": seq,
                "data": _b64(sealed[:-16]),
                "tag": _b64(sealed[-16:]),
            },
        }

    def _dispatch(self, request: dict) -> dict:
        method = request["method"]
        params = request.get("params", {})
        if method == "get_device_info":
            return {"error_code": 0, "result": DEVICE_INFO}
        if method == "get_wireless_scan_info":
            start = params["start_index"]
            page = [
                {**net, "ssid": _b64(str(net["ssid"]).encode())}
                for net in NETWORKS[start : start + self.page_size]
            ]
            return {"error_code": 0, "result": {"ap_list": page, "sum": len(NETWORKS)}}
        if method == "set_wifi_info":
            self.wifi = params
            return {"error_code": 0, "result": {}}
        if method == "device_reboot":
            self.rebooted = params
            return {"error_code": 0, "result": {}}
        if method == "get_wifi_conn_status":
            state = self.wifi_states[min(self.status_polls, len(self.wifi_states) - 1)]
            self.status_polls += 1
            return {
                "error_code": 0,
                "result": {"status": state, "ssid": _b64(b"HomeWiFi")},
            }
        return {"error_code": -1002}
