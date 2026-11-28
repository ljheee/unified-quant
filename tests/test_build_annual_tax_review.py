"""Annual tax review compilation requires exact issuer and panel bindings."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from scripts.build_annual_tax_review import _link_source
from uq.errors import ContractError


def test_source_links_preserve_bytes_without_symlinks(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF-1.4\nissuer")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    destination = tmp_path / "review/documents/event.pdf"
    _link_source(source, digest, destination)
    assert destination.read_bytes() == source.read_bytes()
    assert not destination.is_symlink()


def test_source_checksum_drift_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF-1.4\nissuer")
    with pytest.raises(ContractError):
        _link_source(source, "0" * 64, tmp_path / "review/documents/event.pdf")
