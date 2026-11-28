"""Annual tax review compilation requires exact issuer and panel bindings."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts.build_annual_tax_review import (
    _additional_issuer_notices, _link_source,
)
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


def test_additional_issuer_notice_is_checksum_and_url_bound(tmp_path: Path) -> None:
    pdf = tmp_path / "pdf/002937.XSHE-2024-01-02-1218703104.pdf"
    pdf.parent.mkdir()
    pdf.write_bytes(b"%PDF-1.4\nissuer")
    document = {
        "record_version": 1,
        "kind": "annual_tax_issuer_supplement",
        "entries": [{
            "instrument": "002937.XSHE",
            "ex_date": "2024-01-02",
            "source_record_id": "a" * 64,
            "implementation_announcement_date": "2023-12-25",
            "issuer_notice_date": "2023-12-25",
            "gross_cash_per_share": .1,
            "bonus_shares_per_share": 0.,
            "announcement_id": "1218703104",
            "source_url": (
                "https://static.cninfo.com.cn/finalpage/2023-12-25/1218703104.PDF"
            ),
            "source_document_path": str(pdf.relative_to(tmp_path)),
            "source_document_sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
        }],
    }
    path = tmp_path / "issuer-supplement.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    entries = _additional_issuer_notices(path, digest, tmp_path)
    assert entries[("002937.XSHE", "2024-01-02")]["source_path"] == pdf

    document["entries"][0]["source_url"] = "https://example.com/1218703104.PDF"
    path.write_text(json.dumps(document), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ContractError, match="URL"):
        _additional_issuer_notices(path, digest, tmp_path)
