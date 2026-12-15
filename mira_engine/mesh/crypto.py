"""End-to-end encryption (E2EE) for Mira LAN/Relay Mesh using X25519 + HKDF-SHA256 + AES-256-GCM.

Every Mira node keeps a persistent X25519 private key at ``<MIRA_HOME>/mesh/identity.key``
(mode 0600) and advertises its 32-byte public key in ``PeerCapabilities.e2ee_pubkey``.
When frames traverse a CVM Mesh Relay (or LAN Hub between E2EE-capable peers), the Hub
only sees routing metadata (``from_node``, ``to_node``, ``id``) and opaque ciphertext.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import secrets
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from mira_engine.config.paths import get_mesh_dir
from mira_engine.mesh.auth import _write_text_atomic_private

IDENTITY_KEY_FILENAME = "identity.key"
_HKDF_INFO_PREFIX = b"mira-mesh-e2ee-v1|"
_NONCE_BYTES = 12


class MeshCryptoError(ValueError):
    """Raised when E2EE key derivation, encryption, or authentication fails."""


def _encode_b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _decode_b64(value: str, *, expected_len: int | None = None) -> bytes:
    if not isinstance(value, str) or not value:
        raise MeshCryptoError("Missing base64 cryptographic field")
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MeshCryptoError(f"Invalid base64 cryptographic field: {exc}") from None
    if expected_len is not None and len(raw) != expected_len:
        raise MeshCryptoError(f"Expected {expected_len} bytes, got {len(raw)}")
    return raw


class MeshIdentity:
    """Persistent X25519 node identity keypair."""

    def __init__(self, private_key: x25519.X25519PrivateKey) -> None:
        self._private = private_key
        pub_bytes = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self._public_bytes = pub_bytes
        self._public_b64 = _encode_b64(pub_bytes)
        self._shared_cache: dict[tuple[str, str, str], bytes] = {}

    @property
    def public_key_b64(self) -> str:
        return self._public_b64

    @classmethod
    def generate(cls) -> "MeshIdentity":
        return cls(x25519.X25519PrivateKey.generate())

    @classmethod
    def load_or_create(cls, home: Path | None = None) -> "MeshIdentity":
        path = get_mesh_dir(home) / IDENTITY_KEY_FILENAME
        try:
            raw_b64 = path.read_text(encoding="utf-8").strip()
            if raw_b64:
                key_bytes = _decode_b64(raw_b64, expected_len=32)
                return cls(x25519.X25519PrivateKey.from_private_bytes(key_bytes))
        except (OSError, ValueError, MeshCryptoError):
            pass

        private_key = x25519.X25519PrivateKey.generate()
        raw = private_key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
        _write_text_atomic_private(path, _encode_b64(raw) + "\n")
        if os.name != "nt":
            try:
                path.chmod(0o600)
            except OSError:
                pass
        return cls(private_key)

    def _derive_key(self, peer_pubkey_b64: str, node_a: str, node_b: str) -> bytes:
        ordered = tuple(sorted((node_a, node_b)))
        cache_key = (peer_pubkey_b64, ordered[0], ordered[1])
        cached = self._shared_cache.get(cache_key)
        if cached is not None:
            return cached
        peer_bytes = _decode_b64(peer_pubkey_b64, expected_len=32)
        try:
            peer_pub = x25519.X25519PublicKey.from_public_bytes(peer_bytes)
            shared = self._private.exchange(peer_pub)
        except Exception as exc:
            raise MeshCryptoError(f"X25519 key exchange failed: {exc}") from None
        info = _HKDF_INFO_PREFIX + f"{ordered[0]}|{ordered[1]}".encode("utf-8")
        derived = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=info,
        ).derive(shared)
        if len(self._shared_cache) > 256:
            self._shared_cache.clear()
        self._shared_cache[cache_key] = derived
        return derived

    def encrypt_frame(
        self,
        *,
        peer_pubkey_b64: str,
        from_node: str,
        to_node: str,
        frame_id: str,
        inner_frame: dict[str, Any],
    ) -> dict[str, str]:
        """Encrypt ``inner_frame`` for ``to_node`` with AAD binding routing metadata."""
        key = self._derive_key(peer_pubkey_b64, from_node, to_node)
        nonce = secrets.token_bytes(_NONCE_BYTES)
        aad = f"{from_node}->{to_node}:{frame_id}".encode("utf-8")
        plaintext = json.dumps(inner_frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
        return {
            "sender_pubkey": self._public_b64,
            "nonce": _encode_b64(nonce),
            "ciphertext": _encode_b64(ciphertext),
        }

    def decrypt_frame(
        self,
        *,
        peer_pubkey_b64: str,
        from_node: str,
        to_node: str,
        frame_id: str,
        nonce_b64: str,
        ciphertext_b64: str,
    ) -> dict[str, Any]:
        """Authenticate and decrypt an incoming E2EE envelope."""
        key = self._derive_key(peer_pubkey_b64, from_node, to_node)
        nonce = _decode_b64(nonce_b64, expected_len=_NONCE_BYTES)
        ciphertext = _decode_b64(ciphertext_b64)
        aad = f"{from_node}->{to_node}:{frame_id}".encode("utf-8")
        try:
            plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
        except InvalidTag as exc:
            raise MeshCryptoError("E2EE authentication tag verification failed") from exc
        try:
            data = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MeshCryptoError(f"Decrypted E2EE payload is not valid JSON: {exc}") from None
        if not isinstance(data, dict):
            raise MeshCryptoError("Decrypted E2EE payload must be a JSON object")
        return data
