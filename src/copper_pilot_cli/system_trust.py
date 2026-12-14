"""Verify TLS with the operating system's trust store (like pip >= 24.2).

httpx and our WebSocket contexts default to certifi's bundled roots, so behind
corporate HTTPS inspection (Zscaler, Netskope, antivirus scanning) the company
root that IT installed in the OS is rejected with "self signed certificate in
certificate chain" while browsers work. truststore verifies with the OS
(macOS Security framework, Windows CryptoAPI, system OpenSSL on Linux), which
also honours the OS's distrust and revocation settings.

Opt out with COPPER_PILOT_DISABLE_SYSTEM_CA=1 (certifi stays in use).
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


def use_system_trust_store() -> bool:
    """Switch this process to OS certificate verification. Call before any TLS connection."""
    if os.environ.get("COPPER_PILOT_DISABLE_SYSTEM_CA") == "1":
        return False
    try:
        import truststore

        truststore.inject_into_ssl()
    except Exception as exc:  # unsupported platform or import failure: keep certifi
        logger.warning("TLS: OS trust store unavailable, using certifi: %s", exc)
        return False
    return True
