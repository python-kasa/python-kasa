import ssl

from kasa.transports.sslcontext import create_ssl_context, get_ssl_context


async def test_ssl_context_extends_python_defaults_with_legacy_suites() -> None:
    """Some ciphers are added on top of Python's defaults for compatibility."""
    default = {c["name"] for c in ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).get_ciphers()}
    enabled = {c["name"] for c in (await get_ssl_context()).get_ciphers()}
    assert default <= enabled
    assert {"AES128-GCM-SHA256", "AES256-SHA"} <= enabled
    # TPAP offered these for TLS mode 1 before it used this context
    assert {"ECDHE-ECDSA-AES128-SHA", "ECDHE-ECDSA-AES256-SHA"} <= enabled


async def test_create_ssl_context_has_the_shared_suites() -> None:
    """A transport that verifies builds on the same suites, in a new context."""
    shared = await get_ssl_context()
    created = create_ssl_context()

    assert created is not shared
    assert created.get_ciphers() == shared.get_ciphers()
    assert created.verify_mode == ssl.CERT_NONE
    assert not created.check_hostname
