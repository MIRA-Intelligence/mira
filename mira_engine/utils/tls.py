"""The TLS trust store of a frozen (PyInstaller) build.

OpenSSL's compiled-in paths (e.g. the macOS builder's Python.framework)
may not exist on a user's machine, leaving HTTPS and Mesh WSS clients
without trusted roots. Before clients cache default contexts, use the
packaged certifi bundle only when both paths and operator overrides are
absent. Development installs and explicit CA settings are left alone.
"""

from __future__ import annotations

import os
import ssl
import sys
from collections.abc import Callable, Mapping, MutableMapping


def pick_ca_bundle(
    *,
    frozen: bool,
    environ: Mapping[str, str],
    cafile: str | None,
    capath: str | None,
    certifi_where: Callable[[], str] | None,
) -> str | None:
    """The CA file to force via ``SSL_CERT_FILE``, or None to leave OpenSSL alone.

    ``cafile`` / ``capath`` are OpenSSL's defaults *as they exist on this
    machine* (``ssl.get_default_verify_paths()`` returns None for a missing
    one). Pure, so the decision is testable without a frozen build.
    """
    if not frozen:
        return None
    if environ.get("SSL_CERT_FILE") or environ.get("SSL_CERT_DIR"):
        return None  # the operator decided; maybe a corporate CA bundle
    if cafile or capath:
        return None  # the compiled-in path happens to exist here
    if certifi_where is None:
        return None
    try:
        path = certifi_where()
    except Exception:  # noqa: BLE001 - a broken certifi must not stop the executable
        return None
    return path if path and os.path.isfile(path) else None


def ensure_ca_bundle(environ: MutableMapping[str, str] = os.environ) -> str | None:
    """Repair the frozen build's trust store if needed; returns the path forced, if any."""
    paths = ssl.get_default_verify_paths()
    try:
        from certifi import where
    except ImportError:
        where = None
    chosen = pick_ca_bundle(
        frozen=bool(getattr(sys, "frozen", False)),
        environ=environ,
        cafile=paths.cafile,
        capath=paths.capath,
        certifi_where=where,
    )
    if chosen:
        environ["SSL_CERT_FILE"] = chosen
    return chosen
