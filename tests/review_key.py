from __future__ import annotations

import os
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


_KEY_DIRECTORY = tempfile.TemporaryDirectory(prefix="uq-test-reviewer-")


def _write_test_reviewer_key(filename: str, seed: bytes) -> Path:
    path = Path(_KEY_DIRECTORY.name) / filename
    key = Ed25519PrivateKey.from_private_bytes(seed)
    payload = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as target:
        target.write(payload)
    os.chmod(path, 0o600)
    return path


REVIEWER_PRIVATE_KEY = _write_test_reviewer_key("ed25519-private.pem", bytes(32))
REVIEWER_V3_PRIVATE_KEY = _write_test_reviewer_key("ed25519-v3-private.pem", bytes([1] * 32))
