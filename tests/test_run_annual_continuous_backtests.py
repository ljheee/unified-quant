"""Paired annual backtests pin target publication and v5 configuration."""

from __future__ import annotations

import json

from scripts.run_annual_continuous_backtests import _read_target_report


def test_target_publication_report_identity_is_required(tmp_path):
    path = tmp_path / "targets.json"
    path.write_text(json.dumps({
        "kind": "annual_target_candidate_publication",
        "partition_count": 488,
    }), encoding="utf-8")
    try:
        _read_target_report(path)
    except Exception as exc:
        assert "identity" in str(exc)
    else:
        raise AssertionError("unpinned target report was accepted")
