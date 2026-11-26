"""Issuer PDF acquisition caches verified candidates without overwriting bytes."""

from __future__ import annotations

import pytest

from scripts.capture_issuer_dividend_notices import cache_pdf
from uq.errors import ContractError


def _candidate() -> dict:
    return {"instrument": "600188.XSHG", "ex_date": "2023-07-17",
            "announcement_id": "1217254673",
            "url": "https://static.cninfo.com.cn/finalpage/2023-07-10/1217254673.PDF"}


def test_cache_pdf_creates_once_and_refuses_invalid_existing_bytes(tmp_path) -> None:
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return b"%PDF-1.4\n" + b"x" * 120

    first = cache_pdf(_candidate(), directory=tmp_path, fetch=fetch)
    assert first["disposition"] == "new"
    again = cache_pdf(_candidate(), directory=tmp_path, fetch=fetch)
    assert again["disposition"] == "existing"
    assert len(calls) == 1
    (tmp_path / first["file"]).write_bytes(b"corrupt")
    with pytest.raises(ContractError, match="existing issuer PDF cache is invalid"):
        cache_pdf(_candidate(), directory=tmp_path, fetch=fetch)


def test_cache_pdf_refuses_wrong_host_and_non_pdf_response(tmp_path) -> None:
    candidate = _candidate()
    candidate["url"] = "https://example.com/finalpage/2023-07-10/1217254673.PDF"
    with pytest.raises(ContractError, match="unsafe"):
        cache_pdf(candidate, directory=tmp_path, fetch=lambda _url: b"%PDF-1.4" + b"x" * 120)
    with pytest.raises(ContractError, match="not a complete PDF"):
        cache_pdf(_candidate(), directory=tmp_path, fetch=lambda _url: b"<html>blocked</html>")
