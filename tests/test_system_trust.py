from __future__ import annotations

import asyncio
import shutil
import ssl
import subprocess
import sys
from pathlib import Path

import pytest
import truststore

from copper_pilot_cli.system_trust import use_system_trust_store


@pytest.fixture(autouse=True)
def restore_ssl():
    original = ssl.SSLContext
    yield
    truststore.extract_from_ssl()
    assert ssl.SSLContext is original


def test_switches_to_os_verification(monkeypatch):
    monkeypatch.delenv("COPPER_PILOT_DISABLE_SYSTEM_CA", raising=False)
    assert use_system_trust_store() is True
    assert ssl.SSLContext is truststore.SSLContext
    # The contexts httpx and our WebSocket code build now verify with the OS.
    assert isinstance(ssl.create_default_context(), truststore.SSLContext)


def test_opt_out_keeps_certifi(monkeypatch):
    monkeypatch.setenv("COPPER_PILOT_DISABLE_SYSTEM_CA", "1")
    original = ssl.SSLContext
    assert use_system_trust_store() is False
    assert ssl.SSLContext is original


def test_falls_back_when_truststore_is_unavailable(monkeypatch):
    monkeypatch.delenv("COPPER_PILOT_DISABLE_SYSTEM_CA", raising=False)
    monkeypatch.setitem(sys.modules, "truststore", None)  # import raises ImportError
    original = ssl.SSLContext
    assert use_system_trust_store() is False
    assert ssl.SSLContext is original


def _openssl(*args: str) -> None:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl not installed")
    subprocess.run([openssl, *args], check=True, capture_output=True)  # noqa: S603 - fixed argv, test certs


def test_untrusted_inspection_root_is_still_rejected(tmp_path: Path, monkeypatch):
    """Security: OS verification must still refuse a root the OS does not trust."""
    monkeypatch.delenv("COPPER_PILOT_DISABLE_SYSTEM_CA", raising=False)
    root_key, root, leaf_key, leaf, csr = (
        tmp_path / n for n in ("rk", "r.pem", "lk", "l.pem", "l.csr")
    )
    _openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "2",
        "-keyout",
        str(root_key),
        "-out",
        str(root),
        "-subj",
        "/CN=Untrusted Inspection Root CA",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign",
    )
    _openssl(
        "req",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(leaf_key),
        "-out",
        str(csr),
        "-subj",
        "/CN=localhost",
    )
    ext = tmp_path / "ext"
    ext.write_text("subjectAltName=DNS:localhost\n")
    _openssl(
        "x509",
        "-req",
        "-in",
        str(csr),
        "-CA",
        str(root),
        "-CAkey",
        str(root_key),
        "-CAcreateserial",
        "-days",
        "2",
        "-out",
        str(leaf),
        "-extfile",
        str(ext),
    )
    chain = tmp_path / "chain.pem"
    chain.write_text(leaf.read_text() + root.read_text())

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(chain), str(leaf_key))
    assert use_system_trust_store() is True

    async def scenario() -> None:
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0, ssl=server_ctx)
        port = server.sockets[0].getsockname()[1]
        try:
            with pytest.raises(ssl.SSLCertVerificationError):
                _, writer = await asyncio.open_connection(
                    "127.0.0.1", port, ssl=ssl.create_default_context(), server_hostname="localhost"
                )
                writer.close()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())
