"""Paired annual backtests pin target publication and v5 configuration."""

from __future__ import annotations

import hashlib
import json

from scripts.run_annual_continuous_backtests import _read_target_report


def test_target_publication_report_identity_is_required(tmp_path):
    path = tmp_path / "targets.json"
    payload = {
        "kind": "annual_target_candidate_publication",
        "partition_count": 488,
    }
    raw = json.dumps(payload).encode()
    path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    try:
        _read_target_report(path, "0" * 64)
    except Exception as exc:
        assert "identity" in str(exc)
    else:
        raise AssertionError("unpinned target report was accepted")
    assert _read_target_report(path, digest)["kind"] == (
        "annual_target_candidate_publication"
    )
